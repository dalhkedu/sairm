"""
SAIRM — Atualizador de dados com rate limiter MENSAL rigoroso e
versionamento IMUTÁVEL de snapshots.

Rate limiter (quota exata de 30 chamadas por ciclo mensal):
  - O limite é configurável via MONTHLY_REQUEST_LIMIT em data/manifest.json
    (ou env MONTHLY_REQUEST_LIMIT). Alterar o número não exige tocar na lógica.
  - O contador zera no primeiro dia de cada mês (ciclo "AAAA-MM" em UTC).
  - O intervalo mínimo entre chamadas é proporcional aos dias do mês:
        intervalo = dias_no_mes * 86400 / limite
    (fev/28d → 22,40h · abr/30d → 24,00h · jan/31d → 24,80h), de modo que
    limite × intervalo == duração exata do ciclo.
  - O consumo da quota é PERSISTIDO ANTES da chamada de rede: se o processo
    morrer no meio, a quota não é "queimada" silenciosamente sem registro.
  - Toda chamada disparada produz efeito observável: snapshot em
    data/history/ + registro com http_status/resultado em rate_limiter.registros
    (sucesso OU erro). Execuções bloqueadas pelo limiter não disparam
    requisições e são registradas como "nao_disparada" (não consomem quota).

Persistência versionada (imutável):
  - data/history/<dataset>-<ID>.json, ID = ISO 8601 UTC com dois-pontos →
    hífen (AAAA-MM-DDTHH-MM-SSZ), nunca sobrescrito.
  - data/manifest.json é o índice de versões + estado do limiter.
  - Retenção: env SAIRM_MAX_SNAPSHOTS (padrão 720).
"""

import calendar
import datetime
import hashlib
import json
import os
import random
import sys
import time

import requests
import yfinance as yf

# --- CONFIGURAÇÕES ---
API_KEY = os.environ.get("ALPHA_VANTAGE_KEY")
TICKERS = ["NVDA", "AMD", "MSFT", "CEG", "VST"]
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
HISTORY_DIR = os.path.join(DATA_DIR, "history")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")
MAX_SNAPSHOTS = int(os.environ.get("SAIRM_MAX_SNAPSHOTS", "720"))
LIMITE_PADRAO = 30  # usado apenas se o manifest não definir MONTHLY_REQUEST_LIMIT

FMT_ISO = "%Y-%m-%dT%H:%M:%SZ"


def iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime(FMT_ISO)


# =========================================================================
# RATE LIMITER MENSAL
# =========================================================================

def ler_limite_mensal(manifest: dict) -> int:
    """Fonte de verdade da quota: MONTHLY_REQUEST_LIMIT no manifest.json
    (override opcional via env, para emergências). Lógica não muda se o
    provedor alterar o limite — basta editar o manifest."""
    valor = os.environ.get("MONTHLY_REQUEST_LIMIT") or manifest.get("MONTHLY_REQUEST_LIMIT", LIMITE_PADRAO)
    return max(1, int(valor))


def calcular_intervalo_alvo(agora: datetime.datetime, limite: int):
    """Intervalo mínimo entre chamadas, proporcional aos dias do ciclo."""
    dias = calendar.monthrange(agora.year, agora.month)[1]
    segundos_mes = dias * 86400
    return segundos_mes / limite, dias


def preparar_ciclo(manifest: dict, agora: datetime.datetime):
    """Garante o estado do limiter para o ciclo corrente. Reseta a contagem
    no primeiro dia de cada mês (mudança de ciclo AAAA-MM)."""
    limite = ler_limite_mensal(manifest)
    manifest["MONTHLY_REQUEST_LIMIT"] = limite

    rl = manifest.setdefault("rate_limiter", {})
    rl["monthly_request_limit"] = limite

    ciclo = agora.strftime("%Y-%m")
    if rl.get("ciclo") != ciclo:
        rl["ciclo"] = ciclo
        rl["consumidas"] = 0
        rl["registros"] = []
        rl["ultima_chamada"] = None

    intervalo, dias = calcular_intervalo_alvo(agora, limite)
    rl["dias_no_ciclo"] = dias
    rl["intervalo_alvo_segundos"] = round(intervalo)
    rl.setdefault("consumidas", 0)
    rl.setdefault("registros", [])
    return rl, intervalo


def decidir_chamada(rl: dict, agora: datetime.datetime, intervalo_segundos: float):
    """(permitida, motivo). Puro: recebe o relógio como parâmetro (testável)."""
    if rl.get("consumidas", 0) >= rl["monthly_request_limit"]:
        return False, "quota_mensal_esgotada"
    ultima = rl.get("ultima_chamada")
    if ultima:
        try:
            dt = datetime.datetime.strptime(ultima, FMT_ISO).replace(tzinfo=datetime.timezone.utc)
            if (agora - dt).total_seconds() < intervalo_segundos:
                return False, "bloqueada_intervalo_minimo"
        except ValueError:
            pass  # estado corrompido → conservadoramente permite e registra
    return True, "autorizada"


def registrar(rl: dict, agora: datetime.datetime, resultado: str, detalhe: str = "",
              http_status=None, snapshot_id: str = None):
    """Auditoria obrigatória de cada tentativa. Lista limitada aos últimos 60."""
    rl.setdefault("registros", []).append({
        "timestamp": iso_utc(agora),
        "resultado": resultado,          # sucesso | erro | quota_mensal_esgotada | bloqueada_intervalo_minimo | seed
        "http_status": http_status,
        "snapshot_id": snapshot_id,
        "detalhe": detalhe[:300],
    })
    rl["registros"] = rl["registros"][-60:]
    rl["ultima_verificacao"] = iso_utc(agora)


# =========================================================================
# PERSISTÊNCIA VERSIONADA (IMUTÁVEL)
# =========================================================================

def carregar_manifest() -> dict:
    if os.path.exists(MANIFEST_PATH):
        with open(MANIFEST_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {
        "schema_version": "2.0",
        "atualizado_em": None,
        "MONTHLY_REQUEST_LIMIT": LIMITE_PADRAO,
        "convencao_ids": "Snapshot ISO 8601 UTC com dois-pontos substituidos por hifen para seguranca de filenames (AAAA-MM-DDTHH-MM-SSZ).",
        "politica": "Snapshots em data/history/ sao imutaveis: nunca sobrescritos nem editados. O campo latest de cada dataset aponta para a versao mais recente.",
        "datasets": {},
    }


def salvar_manifest(manifest: dict, agora: datetime.datetime = None):
    if agora:
        manifest["atualizado_em"] = iso_utc(agora)
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(MANIFEST_PATH, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=4, ensure_ascii=False)


def gerar_id_snapshot(agora: datetime.datetime) -> str:
    """2026-12-27T21-11-22Z (ISO 8601 UTC, dois-pontos → hífen)."""
    return agora.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")


def salvar_snapshot(dataset: str, dados: dict, origem: str, manifest: dict = None,
                    agora: datetime.datetime = None) -> str:
    """Grava snapshot imutável e atualiza o índice de versões no manifest."""
    agora = agora or datetime.datetime.now(datetime.timezone.utc)
    manifest = manifest if manifest is not None else carregar_manifest()
    os.makedirs(HISTORY_DIR, exist_ok=True)

    snapshot_id = gerar_id_snapshot(agora)
    caminho_relativo = f"history/{dataset}-{snapshot_id}.json"
    caminho_absoluto = os.path.join(DATA_DIR, caminho_relativo)

    # Nunca sobrescreve: em colisão de ID, espera 1s e regera.
    tentativas = 0
    while os.path.exists(caminho_absoluto) and tentativas < 3:
        time.sleep(1)
        agora = agora + datetime.timedelta(seconds=1)
        snapshot_id = gerar_id_snapshot(agora)
        caminho_relativo = f"history/{dataset}-{snapshot_id}.json"
        caminho_absoluto = os.path.join(DATA_DIR, caminho_relativo)
        tentativas += 1

    dados["schema_version"] = "2.0"
    dados["snapshot_id"] = snapshot_id
    with open(caminho_absoluto, "w", encoding="utf-8") as f:
        json.dump(dados, f, indent=4, ensure_ascii=False)

    entry = manifest.setdefault("datasets", {}).setdefault(
        dataset, {"latest_id": None, "latest": None, "total_versoes": 0, "versoes": []}
    )
    entry["versoes"] = [v for v in entry["versoes"] if v["id"] != snapshot_id]
    entry["versoes"].append({
        "id": snapshot_id,
        "path": caminho_relativo,
        "criado_em": iso_utc(agora),
        "origem": origem,
        "esquema": "2.0",
    })
    entry["latest_id"] = snapshot_id
    entry["latest"] = caminho_relativo
    entry["total_versoes"] = len(entry["versoes"])

    # Retenção: remove apenas os mais antigos; mantidos ficam intocáveis.
    if MAX_SNAPSHOTS > 0 and len(entry["versoes"]) > MAX_SNAPSHOTS:
        for velho in entry["versoes"][:-MAX_SNAPSHOTS]:
            antigo = os.path.join(DATA_DIR, velho["path"])
            if os.path.exists(antigo):
                os.remove(antigo)
        entry["versoes"] = entry["versoes"][-MAX_SNAPSHOTS:]
        entry["total_versoes"] = len(entry["versoes"])

    salvar_manifest(manifest, agora)
    return snapshot_id


def sincronizar_catalogo(manifest: dict, agora: datetime.datetime):
    """Se data/catalog.json divergir do último snapshot do catálogo (por
    sha256), gera um novo snapshot versionado. Assim, toda chamada bem-sucedida
    também deixa catalog.json refletido em data/history/ + manifest."""
    master = os.path.join(DATA_DIR, "catalog.json")
    if not os.path.exists(master):
        return None
    with open(master, "rb") as f:
        hash_master = hashlib.sha256(f.read()).hexdigest()
    latest = manifest.get("datasets", {}).get("catalog", {}).get("latest")
    if latest:
        caminho = os.path.join(DATA_DIR, latest)
        if os.path.exists(caminho):
            with open(caminho, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() == hash_master:
                    return None  # catálogo já versionado, nada a fazer
    with open(master, encoding="utf-8") as f:
        dados = json.load(f)
    dados["catalog_id"] = gerar_id_snapshot(agora)
    return salvar_snapshot("catalog", dados, "sync-catalogo", manifest, agora)


# =========================================================================
# COLETA DE DADOS (com status obrigatório)
# =========================================================================

def obter_precos_reais():
    """Busca preços reais via yfinance. Retorna (tickers, erro|None)."""
    lista_tickers = []
    try:
        dados = yf.download(TICKERS, period="1d", progress=False)["Close"]
        for symbol in TICKERS:
            try:
                price = dados[symbol].iloc[-1]
                change_mock = round(random.uniform(-3.5, 3.5), 2)
                change_str = f"{'+' if change_mock > 0 else ''}{change_mock}%"
                lista_tickers.append({"symbol": symbol, "price": round(float(price), 2), "change": change_str})
            except Exception:
                lista_tickers.append({"symbol": symbol, "price": 0.0, "change": "ERR"})
        return lista_tickers, None
    except Exception as e:
        print(f"Erro no yfinance: {e}")
        return [{"symbol": t, "price": 100.0, "change": "0.0%"} for t in TICKERS], f"yfinance: {e}"


def obter_noticias_reais():
    """Busca notícias na Alpha Vantage. Retorna (noticias, http_status, erro|None).
    NUNCA engole o status da resposta: todo disparo termina com status observável."""
    if not API_KEY:
        return ([{"time": "ERR", "tag": "SISTEMA", "text": "Chave de API não encontrada nos Secrets."}],
                None, "ALPHA_VANTAGE_KEY ausente")
    url = ("https://www.alphavantage.co/query?function=NEWS_SENTIMENT"
           f"&topics=technology&sort=LATEST&apikey={API_KEY}&limit=5")
    try:
        r = requests.get(url, timeout=30)
        status = r.status_code
        try:
            data = r.json()
        except ValueError:
            return ([], status, f"Alpha Vantage respondeu {status} com corpo não-JSON")
        noticias = []
        if "feed" in data:
            for item in data["feed"][:5]:
                dp = item.get("time_published", "")
                hora = dp[9:11] + ":" + dp[11:13] if len(dp) > 12 else "NOVA"
                tag = "MERCADO"
                if "AI" in item["title"] or "Intelligence" in item["title"]:
                    tag = "IA"
                if "Earnings" in item["title"]:
                    tag = "RESULTADOS"
                if "Crypto" in item["title"]:
                    tag = "CRIPTO"
                noticias.append({"time": hora, "tag": tag, "text": item["title"]})
            return noticias, status, None
        aviso = str(data.get("Note") or data.get("Information") or data)[:200]
        return ([{"time": "INFO", "tag": "LIMITE", "text": f"Feed indisponível ({aviso}) — usando fallback."}],
                status, f"Alpha Vantage sem feed (HTTP {status}): {aviso}")
    except Exception as e:
        return ([{"time": "ERR", "tag": "SISTEMA", "text": "Falha de rede ao consultar Alpha Vantage."}],
                None, f"requests: {e}")


def gerar_historico_simulado(valor_base):
    historico = []
    val = valor_base
    for _ in range(12):
        val = val * random.uniform(0.98, 1.02)
        historico.insert(0, round(val, 2))
    return historico


# =========================================================================
# EXECUÇÃO PRINCIPAL
# =========================================================================

def main():
    agora = datetime.datetime.now(datetime.timezone.utc)
    print("Iniciando ciclo do SAIRM updater...")

    # 1. Estado do rate limiter (ciclo mensal + reset no dia 1)
    manifest = carregar_manifest()
    rl, intervalo = preparar_ciclo(manifest, agora)
    limite = rl["monthly_request_limit"]
    print(f"Ciclo {rl['ciclo']} · quota {rl['consumidas']}/{limite} · "
          f"intervalo alvo {intervalo / 3600:.2f}h ({rl['dias_no_ciclo']} dias)")

    # 2. Decisão do limiter
    permitida, motivo = decidir_chamada(rl, agora, intervalo)
    if not permitida:
        # Nenhuma requisição de rede foi disparada → quota NÃO consumida,
        # mas a tentativa fica registrada (observável no painel).
        registrar(rl, agora, motivo, detalhe="Requisição não disparada; quota preservada.")
        salvar_manifest(manifest, agora)
        print(f"Execução encerrada sem chamada de rede: {motivo}")
        return 0

    # 3. Consome e PERSISTE a quota antes do disparo (crash não queima quota
    #    silenciosamente: o consumo já está registrado no manifest).
    rl["consumidas"] += 1
    rl["ultima_chamada"] = iso_utc(agora)
    salvar_manifest(manifest, agora)
    print(f"Quota consumida: {rl['consumidas']}/{limite}. Disparando atualização...")

    # 4. Coleta — toda chamada retorna status (nunca silenciosa)
    tickers_reais, erro_yf = obter_precos_reais()
    noticias_reais, http_status, erro_av = obter_noticias_reais()
    erros = [e for e in (erro_yf, erro_av) if e]
    resultado = "erro" if erros else "sucesso"

    # 5. Snapshot imutável SEMPRE (sucesso ou erro) → efeito observável no painel
    preco_nvda = tickers_reais[0]["price"] if tickers_reais else 800
    risco_bolha = min(preco_nvda / 1000.0, 0.99)
    proxima_janela = iso_utc(agora + datetime.timedelta(seconds=intervalo))

    dados = {
        "metadata": {
            "last_updated": iso_utc(agora),
            "last_updated_br": agora.strftime("%d/%m/%Y %H:%M UTC"),
            "status": "MERCADO AO VIVO" if resultado == "sucesso" else "ATUALIZAÇÃO COM ERRO",
            "origem": "updater",
            "http_status": http_status,
            "erros": erros or None,
            "rate_limiter": {
                "ciclo": rl["ciclo"],
                "consumidas": rl["consumidas"],
                "limite": limite,
                "intervalo_alvo_horas": round(intervalo / 3600, 2),
                "proxima_janela": proxima_janela,
            },
        },
        "market_ticker": tickers_reais,
        "dashboard_metrics": {
            "cer_current": round(random.uniform(0.4, 0.7), 2),
            "rci_current": round(risco_bolha, 2),
            "hsd_current": 24.5,
            "energy_price": 128.40,
            "cer_history": gerar_historico_simulado(0.5),
            "hsd_history_hardware": gerar_historico_simulado(25),
            "hsd_history_software": gerar_historico_simulado(10),
            "rci_data": [85.0, risco_bolha * 100],
            "energy_data": [1.2, 128.40],
        },
        "market_matrix": [
            {"ticker": "NVDA", "company": "Nvidia Corp", "cat": "Infra", "impact": "Crítico",
             "impact_class": "text-green", "risk": "Alto", "risk_class": "risk-high"},
            {"ticker": "MSFT", "company": "Microsoft", "cat": "Cloud", "impact": "Alto",
             "impact_class": "text-green", "risk": "Médio", "risk_class": "risk-med"},
            {"ticker": "CEG", "company": "Constellation", "cat": "Energia", "impact": "Estrutural",
             "impact_class": "text-green", "risk": "Baixo", "risk_class": "risk-low"},
            {"ticker": "CHGG", "company": "Chegg Inc", "cat": "EdTech", "impact": "Negativo",
             "impact_class": "text-red", "risk": "Extremo", "risk_class": "risk-high"},
        ],
        "news_feed": noticias_reais,
    }
    snapshot_id = salvar_snapshot("dashboard", dados, "updater", manifest, agora)

    # 6. Catálogo também sai sincronizado na chamada bem-sucedida
    catalog_snapshot = sincronizar_catalogo(manifest, agora)

    # 7. Registro final de status (auditoria obrigatória)
    registrar(rl, agora, resultado,
              detalhe="; ".join(erros) if erros else "Snapshot gerado com dados de mercado.",
              http_status=http_status, snapshot_id=snapshot_id)
    salvar_manifest(manifest, agora)

    print(f"Snapshot imutável: data/history/dashboard-{snapshot_id}.json")
    if catalog_snapshot:
        print(f"Catálogo re-versionado: data/history/catalog-{catalog_snapshot}.json")
    print(f"Rate limiter: {rl['consumidas']}/{limite} chamadas no ciclo {rl['ciclo']} "
          f"· próxima janela: {proxima_janela}")
    print(f"Update concluído ({resultado}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
