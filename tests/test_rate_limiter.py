"""
Testes do rate limiter mensal do SAIRM (updater.py).
Executar da raiz do projeto:  python tests/test_rate_limiter.py
Usa stubs para yfinance/requests — nenhuma chamada de rede real.
"""
import datetime
import json
import os
import shutil
import sys
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UTC = datetime.timezone.utc

# Env necessária ANTES do import do updater (ele lê API_KEY no módulo)
os.environ["ALPHA_VANTAGE_KEY"] = "chave-falsa-de-teste"

# --- stubs de módulos de rede ANTES de importar o updater ---


class _Serie:
    """Imita Series.iloc do pandas: dados[symbol].iloc[-1] → float"""
    iloc = [189.4]


class _CloseFrame:
    """Imita yf.download(...)['Close'][symbol]"""
    def __getitem__(self, key):
        return _Serie()


yf_stub = types.ModuleType("yfinance")
yf_stub.download = lambda *a, **k: _CloseFrame()
req_stub = types.ModuleType("requests")


class FakeResp:
    status_code = 200

    @staticmethod
    def json():
        return {"feed": [{"title": "AI Earnings test", "time_published": "20261227T210000"}]}


req_stub.get = lambda url, **k: FakeResp()
sys.modules["yfinance"] = yf_stub
sys.modules["requests"] = req_stub

sys.path.insert(0, BASE)
import updater  # noqa: E402


def dt(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def teste_intervalo_proporcional_dias():
    limite = 30
    casos = {"2026-02-01T00:00:00Z": 28 * 86400 / 30,   # fev → 22,40h
             "2026-04-01T00:00:00Z": 30 * 86400 / 30,   # abr → 24,00h
             "2026-01-01T00:00:00Z": 31 * 86400 / 30}   # jan → 24,80h
    for iso, esperado in casos.items():
        intervalo, dias = updater.calcular_intervalo_alvo(dt(iso), limite)
        assert abs(intervalo - esperado) < 1e-6, f"{iso}: {intervalo} != {esperado}"
        # quota × intervalo == duração exata do ciclo, qualquer que seja o mês
        assert abs(intervalo * limite - dias * 86400) < 1e-6
    print("OK  intervalo proporcional aos dias (28/30/31) com quota exata de 30")


def teste_reset_primeiro_dia_mes():
    manifest = {"MONTHLY_REQUEST_LIMIT": 30,
                "rate_limiter": {"ciclo": "2026-01", "consumidas": 30,
                                 "ultima_chamada": "2026-01-31T23:00:00Z", "registros": [{}]}}
    agora = dt("2026-02-01T00:30:00Z")
    rl, intervalo = updater.preparar_ciclo(manifest, agora)
    assert rl["ciclo"] == "2026-02" and rl["consumidas"] == 0 and rl["ultima_chamada"] is None
    permitida, motivo = updater.decidir_chamada(rl, agora, intervalo)
    assert permitida, motivo
    print("OK  contador zera no primeiro dia do mês (2026-01 → 2026-02)")


def teste_quota_esgotada_dentro_do_ciclo():
    manifest = {"MONTHLY_REQUEST_LIMIT": 30,
                "rate_limiter": {"ciclo": "2026-01", "consumidas": 30,
                                 "ultima_chamada": "2026-01-31T23:00:00Z", "registros": []}}
    agora = dt("2026-01-31T23:30:00Z")
    rl, intervalo = updater.preparar_ciclo(manifest, agora)
    permitida, motivo = updater.decidir_chamada(rl, agora, intervalo)
    assert not permitida and motivo == "quota_mensal_esgotada"
    print("OK  31ª chamada do mês é bloqueada sem queimar quota")


def teste_bloqueio_por_intervalo():
    manifest = {"MONTHLY_REQUEST_LIMIT": 30,
                "rate_limiter": {"ciclo": "2026-01", "consumidas": 5,
                                 "ultima_chamada": "2026-01-15T10:00:00Z", "registros": []}}
    rl, intervalo = updater.preparar_ciclo(manifest, dt("2026-01-15T11:00:00Z"))
    permitida, motivo = updater.decidir_chamada(rl, dt("2026-01-15T11:00:00Z"), intervalo)
    assert not permitida and motivo == "bloqueada_intervalo_minimo"
    # 25h depois (jan: alvo 24,8h) → liberada
    permitida2, _ = updater.decidir_chamada(rl, dt("2026-01-16T11:00:00Z"), intervalo)
    assert permitida2
    print("OK  intervalos distribuídos proporcionalmente (bloqueio < 24,8h em janeiro)")


def teste_limite_configuravel_sem_tocar_logica():
    # Provedor mudou o limite: basta editar MONTHLY_REQUEST_LIMIT no manifest
    manifest = {"MONTHLY_REQUEST_LIMIT": 12,
                "rate_limiter": {"ciclo": "2026-01", "consumidas": 12, "ultima_chamada": None, "registros": []}}
    agora = dt("2026-01-15T00:00:00Z")
    rl, intervalo = updater.preparar_ciclo(manifest, agora)
    assert rl["monthly_request_limit"] == 12
    assert abs(intervalo - 31 * 86400 / 12) < 1e-6
    permitida, motivo = updater.decidir_chamada(rl, agora, intervalo)
    assert not permitida and motivo == "quota_mensal_esgotada"
    print("OK  MONTHLY_REQUEST_LIMIT configurável no manifest sem mudar a lógica")


def _ler_manifest(tmp):
    with open(os.path.join(tmp, "manifest.json"), encoding="utf-8") as f:
        return json.load(f)


def _abrir_janela(tmp):
    """Simula o decurso do intervalo mínimo entre execuções."""
    m = _ler_manifest(tmp)
    m["rate_limiter"]["ultima_chamada"] = None
    with open(os.path.join(tmp, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(m, f, indent=4, ensure_ascii=False)


def teste_fluxo_completo_status_observavel():
    """Ponta a ponta em diretório temporário: sucesso produz snapshot +
    registro com http_status; execução dentro do intervalo não dispara rede
    nem consome quota; erro de rede registra status + snapshot de erro."""
    tmp = os.path.join(BASE, "tests", "_tmp_data")
    if os.path.exists(tmp):
        shutil.rmtree(tmp)
    # Replica o repositório de dados (inclui history/ para os hashes baterem)
    shutil.copytree(os.path.join(BASE, "data"), tmp)

    orig = (updater.DATA_DIR, updater.HISTORY_DIR, updater.MANIFEST_PATH)
    updater.DATA_DIR, updater.HISTORY_DIR, updater.MANIFEST_PATH = (
        tmp, os.path.join(tmp, "history"), os.path.join(tmp, "manifest.json"))
    try:
        # 1ª execução: autorizada → snapshot + status 200 registrado
        assert updater.main() == 0
        m = _ler_manifest(tmp)
        rl = m["rate_limiter"]
        assert rl["consumidas"] == 1, rl
        ultimo = rl["registros"][-1]
        assert ultimo["resultado"] == "sucesso" and ultimo["http_status"] == 200, ultimo
        assert ultimo["snapshot_id"], "sucesso deve produzir snapshot_id"
        snap = os.path.join(tmp, m["datasets"]["dashboard"]["latest"])
        assert os.path.exists(snap), "snapshot imutável deve existir"
        d = json.load(open(snap, encoding="utf-8"))
        assert d["metadata"]["status"] == "MERCADO AO VIVO", d["metadata"]
        assert m["datasets"]["dashboard"]["total_versoes"] == 2, "seed + novo snapshot"
        # catálogo íntegro (hash igual → nenhum snapshot novo)
        assert m["datasets"]["catalog"]["total_versoes"] == 1
        print("OK  chamada disparada → snapshot + manifest + registro com HTTP 200")

        # 2ª execução imediata: bloqueada pelo intervalo, SEM rede, quota preservada
        assert updater.main() == 0
        m = _ler_manifest(tmp)
        rl = m["rate_limiter"]
        assert rl["consumidas"] == 1, "execução bloqueada não pode consumir quota"
        assert rl["registros"][-1]["resultado"] == "bloqueada_intervalo_minimo"
        assert m["datasets"]["dashboard"]["total_versoes"] == 2, "nenhum snapshot novo em bloqueio"
        print("OK  dentro do intervalo: sem requisição, quota preservada, tentativa registrada")

        # 3ª execução com erro de rede: quota consumida, mas status de erro
        # OBRIGATORIAMENTE observável (snapshot de erro + registro)
        _abrir_janela(tmp)

        def boom(url, **k):
            raise ConnectionError("timeout simulado")
        req_stub.get = boom
        assert updater.main() == 0
        m = _ler_manifest(tmp)
        rl = m["rate_limiter"]
        assert rl["consumidas"] == 2
        ultimo = rl["registros"][-1]
        assert ultimo["resultado"] == "erro" and ultimo["snapshot_id"], ultimo
        snap = os.path.join(tmp, m["datasets"]["dashboard"]["latest"])
        d = json.load(open(snap, encoding="utf-8"))
        assert d["metadata"]["status"] == "ATUALIZAÇÃO COM ERRO", d["metadata"]
        assert d["metadata"]["erros"], "erros devem ser persistidos no snapshot"
        print("OK  erro de rede → snapshot de erro + registro (nenhuma chamada silenciosa)")

        # 4ª execução com HTTP 429 do provedor: status propagado no registro
        _abrir_janela(tmp)

        class Resp429:
            status_code = 429

            @staticmethod
            def json():
                return {"Note": "Thank you for using Alpha Vantage! Standard API rate limit exceeded."}
        req_stub.get = lambda url, **k: Resp429()
        assert updater.main() == 0
        m = _ler_manifest(tmp)
        ultimo = m["rate_limiter"]["registros"][-1]
        assert ultimo["http_status"] == 429 and ultimo["resultado"] == "erro", ultimo
        print("OK  HTTP 429 do provedor → status retornado e registrado")
    finally:
        updater.DATA_DIR, updater.HISTORY_DIR, updater.MANIFEST_PATH = orig
        req_stub.get = lambda url, **k: FakeResp()
        shutil.rmtree(tmp)


if __name__ == "__main__":
    teste_intervalo_proporcional_dias()
    teste_reset_primeiro_dia_mes()
    teste_quota_esgotada_dentro_do_ciclo()
    teste_bloqueio_por_intervalo()
    teste_limite_configuravel_sem_tocar_logica()
    teste_fluxo_completo_status_observavel()
    print("\nTODOS OS TESTES DO RATE LIMITER PASSARAM ✔")
