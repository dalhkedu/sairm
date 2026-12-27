// ============================================================================
// SAIRM — Monitor de Risco Sistêmico de IA
// Lógica da aplicação: carregamento dinâmico de JSONs versionados (manifest +
// snapshots imutáveis ISO 8601), catálogo de empresas e análise histórica.
// Compatível com GitHub Pages (apenas fetch estático, sem servidor).
// ============================================================================

const DATA_BASE = './data';
const MANIFEST_URL = `${DATA_BASE}/manifest.json`;
// Fallbacks de compatibilidade (deploy antigo / manifest ausente):
const LEGACY_FALLBACKS = {
    dashboard: './dashboard_data.json',
    catalog: `${DATA_BASE}/catalog.json`
};

const PALETA = ['#39ff14', '#ffbf00', '#ff073a', '#00b4ff', '#b967ff', '#ff8c42', '#1de9b6', '#f06292'];

let charts = {};
let estado = {
    manifest: null,
    dashboard: null,
    catalogo: null,
    versaoDashboard: 'latest',
    empresasSelecionadas: new Set(['NVDA', 'MSFT', 'CEG', 'CHGG', 'OPENAI', 'CRWV'])
};

// ---------------------------------------------------------------------------
// Infraestrutura de dados
// ---------------------------------------------------------------------------

async function fetchJson(url) {
    const resposta = await fetch(url, { cache: 'no-store' });
    if (!resposta.ok) throw new Error(`Falha ao carregar ${url} (HTTP ${resposta.status})`);
    return resposta.json();
}

async function carregarManifest() {
    try {
        estado.manifest = await fetchJson(MANIFEST_URL);
        console.info('[SAIRM] Manifest de versões carregado.');
    } catch (erro) {
        console.warn('[SAIRM] Manifest indisponível, usando fallback legado.', erro);
        estado.manifest = null;
    }
    renderizarRateLimiter();
}

/**
 * Exibe o estado do rate limiter mensal definido no manifest
 * (MONTHLY_REQUEST_LIMIT + consumo do ciclo + último status de resposta).
 * Toda chamada disparada pelo updater deixa registro observável aqui.
 */
function renderizarRateLimiter() {
    const el = document.getElementById('rate-limiter-info');
    if (!el) return;
    const rl = estado.manifest?.rate_limiter;
    if (!rl) {
        el.innerHTML = 'Rate limiter: <span class="text-muted">estado indisponível</span>';
        return;
    }
    const registros = rl.registros ?? [];
    const ultimo = registros[registros.length - 1] ?? null;
    const horas = ((rl.intervalo_alvo_segundos ?? 0) / 3600).toFixed(1).replace('.', ',');
    const esgotada = (rl.consumidas ?? 0) >= (rl.monthly_request_limit ?? 30);
    const cor = ultimo?.resultado === 'erro' ? 'text-red' : (esgotada ? 'text-amber' : 'text-green');
    const statusTexto = ultimo ? `${ultimo.resultado}${ultimo.http_status ? ` (HTTP ${ultimo.http_status})` : ''}` : '—';
    el.innerHTML = `Rate limiter: <b class="${cor}">${rl.consumidas ?? 0}/${rl.monthly_request_limit}</b> chamadas · ciclo ${rl.ciclo ?? '--'} · intervalo ${horas}h · último status: <b class="${cor}">${statusTexto}</b>`;
}

/**
 * Resolve o snapshot "mais recente" de um dataset via manifest.
 * Fallback em cadeia: manifest -> snapshot mais recente -> URL legada.
 */
async function resolverDataset(chave) {
    const dataset = estado.manifest?.datasets?.[chave];
    if (dataset?.latest) {
        try {
            return await fetchJson(`${DATA_BASE}/${dataset.latest}`);
        } catch (erro) {
            console.warn(`[SAIRM] Snapshot ${chave} do manifest falhou, tentando fallback.`, erro);
        }
    }
    return await fetchJson(LEGACY_FALLBACKS[chave]);
}

/** Carrega uma versão específica do dashboard (fallback para versões anteriores). */
async function carregarVersaoDashboard(idVersao) {
    if (idVersao === 'latest' || !estado.manifest) {
        estado.dashboard = await resolverDataset('dashboard');
    } else {
        const entrada = estado.manifest.datasets?.dashboard?.versoes?.find(v => v.id === idVersao);
        if (!entrada) throw new Error(`Versão ${idVersao} não encontrada no manifest.`);
        estado.dashboard = await fetchJson(`${DATA_BASE}/${entrada.path}`);
    }
    estado.versaoDashboard = idVersao;
    renderizarDashboard(estado.dashboard);
}

function popularSeletorVersoes() {
    const select = document.getElementById('version-select');
    if (!select) return;
    const versoes = estado.manifest?.datasets?.dashboard?.versoes ?? [];
    select.innerHTML = '<option value="latest">Mais recente (padrão)</option>';
    // Lista da mais antiga para a mais recente, exceto a atual
    [...versoes].reverse().forEach(v => {
        const opt = document.createElement('option');
        opt.value = v.id;
        opt.textContent = `${v.id} (${v.origem ?? 'auto'})`;
        select.appendChild(opt);
    });
    select.onchange = async (e) => {
        try {
            await carregarVersaoDashboard(e.target.value);
        } catch (erro) {
            console.error('[SAIRM] Erro ao trocar versão:', erro);
        }
    };
}

// ---------------------------------------------------------------------------
// Ciclo principal do dashboard
// ---------------------------------------------------------------------------

document.addEventListener('DOMContentLoaded', async () => {
    initCharts();
    await carregarManifest();
    popularSeletorVersoes();
    await atualizarTela();
    // Polling a cada 60s (renova o manifest para detectar novos snapshots)
    setInterval(async () => {
        await carregarManifest();
        if (estado.versaoDashboard === 'latest') popularSeletorVersoes();
        await atualizarTela();
    }, 60000);
});

async function atualizarTela() {
    try {
        await carregarVersaoDashboard(estado.versaoDashboard);
    } catch (erro) {
        console.error('[SAIRM] Erro na coleta de dados do dashboard:', erro);
    }
    try {
        if (!estado.catalogo) {
            estado.catalogo = await resolverDataset('catalog');
            popularFiltrosCatalogo();
        }
        renderizarCatalogo();
        initHistorico();
    } catch (erro) {
        console.error('[SAIRM] Erro ao carregar catálogo histórico:', erro);
    }
}

function renderizarDashboard(data) {
    // 1. Textos e listas
    if (data.metadata) {
        const el = document.getElementById('last-updated');
        if (el) el.innerText = data.metadata.last_updated_br || data.metadata.last_updated || '--';
    }
    if (data.market_ticker) atualizarTicker(data.market_ticker);
    if (data.news_feed) atualizarFeedNoticias(data.news_feed);
    if (data.market_matrix) atualizarTabelaMatriz(data.market_matrix);
    if (data.dashboard_metrics) atualizarMetricasEGraficos(data.dashboard_metrics);

    const rodape = document.getElementById('footer-version');
    if (rodape) {
        const id = data.snapshot_id ?? data.metadata?.last_updated ?? 'desconhecida';
        const total = estado.manifest?.datasets?.dashboard?.total_versoes ?? 1;
        rodape.innerText = `Snapshot ativo: ${id} · ${total} versão(ões) no histórico imutável`;
    }
}

// ---------------------------------------------------------------------------
// Métricas e gráficos do dashboard (schema original preservado)
// ---------------------------------------------------------------------------

function atualizarMetricasEGraficos(metricas) {
    atualizarTexto('cer-value', formatarNumero(metricas.cer_current));
    atualizarTexto('rci-value', formatarNumero(metricas.rci_current));

    // 1. Gráfico CER (linha)
    if (charts.cer && metricas.cer_history) {
        const labels = metricas.cer_history.map((_, i) => `T-${metricas.cer_history.length - i}`);
        charts.cer.data.labels = labels;
        charts.cer.data.datasets[0].data = metricas.cer_history;
        charts.cer.update();
    }

    // 2. Gráfico RCI (barras)
    if (charts.rci) {
        charts.rci.data.datasets[0].data = [metricas.rci_data[0], metricas.rci_current * 100];
        charts.rci.update();
    }

    // 3. Gráfico HSD (duas linhas)
    if (charts.hsd && metricas.hsd_history_hardware) {
        const labels = metricas.hsd_history_hardware.map((_, i) => `T-${i}`);
        charts.hsd.data.labels = labels;
        charts.hsd.data.datasets[0].data = metricas.hsd_history_hardware;
        charts.hsd.data.datasets[1].data = metricas.hsd_history_software;
        charts.hsd.update();
    }

    // 4. Gráfico Energy (barras)
    if (charts.energy && metricas.energy_data) {
        charts.energy.data.datasets[0].data = metricas.energy_data;
        charts.energy.update();
    }
}

function atualizarTexto(id, val) {
    const el = document.getElementById(id);
    if (el) el.innerText = val;
}

function atualizarTicker(tickers) {
    const container = document.getElementById('ticker-content');
    if (!container) return;
    let html = '';
    [...tickers, ...tickers].forEach(t => { // duplicado para o scroll contínuo
        const cor = t.change?.includes('+') ? 'text-green' : 'text-red';
        html += `<span class="ticker-item"><span class="text-amber">${t.symbol}</span> ${formatarNumero(t.price)} <span class="${cor}">(${t.change})</span></span>`;
    });
    container.innerHTML = html;
}

function atualizarFeedNoticias(itens) {
    const container = document.getElementById('news-container');
    if (!container) return;
    container.innerHTML = '';
    itens.forEach(noticia => {
        const div = document.createElement('div');
        div.className = 'news-item';
        div.innerHTML = `<span class="news-time">${noticia.time}</span><span class="news-tag">${noticia.tag}</span>${noticia.text}`;
        container.appendChild(div);
    });
}

function atualizarTabelaMatriz(matriz) {
    const tbody = document.getElementById('table-body');
    if (!tbody) return;
    let html = '';
    matriz.forEach(linha => {
        html += `<tr>
            <td class="text-amber"><b>${linha.ticker}</b></td>
            <td>${linha.company}</td>
            <td>${linha.cat}</td>
            <td class="${linha.impact_class}">${linha.impact}</td>
            <td class="${linha.risk_class}">${linha.risk}</td>
        </tr>`;
    });
    tbody.innerHTML = html;
}

function initCharts() {
    Chart.defaults.color = '#8b9bb4';
    Chart.defaults.borderColor = '#2a3b55';
    Chart.defaults.font.family = "'Courier New', monospace";

    const ctxCer = document.getElementById('chart-cer');
    if (ctxCer) {
        charts.cer = new Chart(ctxCer, {
            type: 'line',
            data: { labels: [], datasets: [{ label: 'Eficiência de Capex', data: [], borderColor: '#ffbf00', backgroundColor: 'rgba(255, 191, 0, 0.1)', fill: true, tension: 0.4 }] },
            options: { plugins: { legend: { display: false } }, scales: { y: { beginAtZero: false } } }
        });
    }

    const ctxRci = document.getElementById('chart-rci');
    if (ctxRci) {
        charts.rci = new Chart(ctxRci, {
            type: 'bar',
            data: { labels: ['Funding VC', 'Receita Cloud'], datasets: [{ label: 'Índice', data: [], backgroundColor: ['#39ff14', '#ff073a'] }] },
            options: { indexAxis: 'y', plugins: { legend: { display: false } } }
        });
    }

    const ctxHsd = document.getElementById('chart-hsd');
    if (ctxHsd) {
        charts.hsd = new Chart(ctxHsd, {
            type: 'line',
            data: { labels: [], datasets: [{ label: 'Hardware', data: [], borderColor: '#39ff14', tension: 0.3 }, { label: 'Software', data: [], borderColor: '#ff073a', borderDash: [5, 5], tension: 0.3 }] },
            options: { plugins: { legend: { position: 'bottom' } } }
        });
    }

    const ctxEnergy = document.getElementById('chart-energy');
    if (ctxEnergy) {
        charts.energy = new Chart(ctxEnergy, {
            type: 'bar',
            data: { labels: ['Vacância %', 'Preço MWh ($)'], datasets: [{ label: 'Status', data: [], backgroundColor: ['#ff073a', '#ffbf00'] }] },
            options: { plugins: { legend: { display: false } } }
        });
    }

    const ctxHistory = document.getElementById('chart-history');
    if (ctxHistory) {
        charts.history = new Chart(ctxHistory, {
            type: 'line',
            data: { labels: [], datasets: [] },
            options: {
                responsive: true,
                plugins: { legend: { position: 'bottom' } },
                scales: { y: { beginAtZero: true, title: { display: true, text: 'Receita (US$ bi)' } } }
            }
        });
    }
}

// ---------------------------------------------------------------------------
// Catálogo ampliado de empresas
// ---------------------------------------------------------------------------

function renderizarCatalogo() {
    const grid = document.getElementById('catalog-grid');
    const contador = document.getElementById('catalog-count');
    if (!grid || !estado.catalogo) return;

    const empresas = estado.catalogo.empresas ?? [];
    const busca = (document.getElementById('catalog-search')?.value ?? '').toLowerCase();
    const filtroSegmento = document.getElementById('catalog-segment-filter')?.value ?? '';
    const filtroCategoria = document.getElementById('catalog-category-filter')?.value ?? '';

    const filtradas = empresas.filter(e => {
        const alvo = `${e.nome} ${e.ticker} ${(e.produtos ?? []).join(' ')} ${e.segmento}`.toLowerCase();
        const okBusca = !busca || alvo.includes(busca);
        const okSegmento = !filtroSegmento || e.segmento === filtroSegmento;
        const okCategoria = !filtroCategoria || e.categoria === filtroCategoria;
        return okBusca && okSegmento && okCategoria;
    });

    if (contador) contador.innerText = `${filtradas.length} de ${empresas.length} empresas`;

    grid.innerHTML = filtradas.map(e => {
        const categoriaLabel = estado.catalogo.categorias?.[e.categoria] ?? e.categoria;
        const categoriaClasse = { beneficiaria: 'badge-green', vulneravel: 'badge-red', emergente: 'badge-amber' }[e.categoria] ?? 'badge-amber';
        return `
        <article class="company-card">
            <header class="company-card-head">
                <span class="company-ticker">${e.ticker}</span>
                <span class="badge ${categoriaClasse}">${categoriaLabel}</span>
            </header>
            <h3 class="company-name">${e.nome}</h3>
            <dl class="company-meta">
                <div><dt>Segmento</dt><dd>${e.segmento}</dd></div>
                <div><dt>Fundação</dt><dd>${e.fundacao}</dd></div>
                <div><dt>Sede</dt><dd>${e.sede}</dd></div>
            </dl>
            <p class="company-profile">${e.perfil}</p>
            <div class="company-products">
                <span class="meta-label">Produtos / Serviços</span>
                <ul>${(e.produtos ?? []).map(p => `<li>${p}</li>`).join('')}</ul>
            </div>
            <footer class="company-card-foot">
                <span>Impacto IA: <b class="${e.impacto_class ?? ''}">${e.impacto_ia}</b></span>
                <span class="${e.risco_class ?? ''}">Risco: ${e.risco}</span>
            </footer>
        </article>`;
    }).join('');
}

function popularFiltrosCatalogo() {
    const empresas = estado.catalogo?.empresas ?? [];
    const segmentoSel = document.getElementById('catalog-segment-filter');
    const categoriaSel = document.getElementById('catalog-category-filter');
    if (segmentoSel) {
        const segmentos = [...new Set(empresas.map(e => e.segmento))].sort();
        segmentos.forEach(s => {
            const opt = document.createElement('option');
            opt.value = s; opt.textContent = s;
            segmentoSel.appendChild(opt);
        });
    }
    if (categoriaSel && estado.catalogo?.categorias) {
        Object.entries(estado.catalogo.categorias).forEach(([chave, rotulo]) => {
            const opt = document.createElement('option');
            opt.value = chave; opt.textContent = rotulo;
            categoriaSel.appendChild(opt);
        });
    }
    ['catalog-search', 'catalog-segment-filter', 'catalog-category-filter'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('input', renderizarCatalogo);
    });
}

// ---------------------------------------------------------------------------
// Camada de análise histórica
// ---------------------------------------------------------------------------

let historicoInicializado = false;

function obterAnosDisponiveis() {
    const anos = new Set();
    (estado.catalogo?.empresas ?? []).forEach(e => {
        Object.keys(e.historico ?? {}).forEach(a => anos.add(Number(a)));
    });
    return [...anos].sort((a, b) => a - b);
}

function initHistorico() {
    if (historicoInicializado) { atualizarAnaliseHistorica(); return; }
    const anos = obterAnosDisponiveis();
    if (!anos.length) return;

    const selInicio = document.getElementById('history-start');
    const selFim = document.getElementById('history-end');
    anos.forEach(a => {
        selInicio?.add(new Option(String(a), a));
        selFim?.add(new Option(String(a), a));
    });
    if (selInicio) selInicio.value = anos[0];
    if (selFim) selFim.value = anos[anos.length - 1];

    // Chips de seleção de empresas
    const container = document.getElementById('history-companies');
    if (container) {
        container.innerHTML = (estado.catalogo.empresas ?? []).map(e => `
            <label class="chip ${estado.empresasSelecionadas.has(e.ticker) ? 'chip-on' : ''}" data-ticker="${e.ticker}">
                <input type="checkbox" value="${e.ticker}" ${estado.empresasSelecionadas.has(e.ticker) ? 'checked' : ''}>
                ${e.ticker}
            </label>`).join('');
        container.querySelectorAll('input[type="checkbox"]').forEach(cb => {
            cb.addEventListener('change', () => {
                cb.checked ? estado.empresasSelecionadas.add(cb.value) : estado.empresasSelecionadas.delete(cb.value);
                cb.closest('.chip')?.classList.toggle('chip-on', cb.checked);
                atualizarAnaliseHistorica();
            });
        });
    }

    selInicio?.addEventListener('change', atualizarAnaliseHistorica);
    selFim?.addEventListener('change', atualizarAnaliseHistorica);

    historicoInicializado = true;
    atualizarAnaliseHistorica();
}

function rangeAnosSelecionado() {
    const inicio = Number(document.getElementById('history-start')?.value ?? 0);
    const fim = Number(document.getElementById('history-end')?.value ?? 0);
    return { inicio, fim };
}

function atualizarAnaliseHistorica() {
    if (!estado.catalogo || !charts.history) return;
    const { inicio, fim } = rangeAnosSelecionado();
    const empresas = (estado.catalogo.empresas ?? []).filter(e => estado.empresasSelecionadas.has(e.ticker));
    const anos = obterAnosDisponiveis().filter(a => a >= inicio && a <= fim);

    // A. Gráfico de linha — evolução de receita por empresa
    charts.history.data.labels = anos.map(String);
    charts.history.data.datasets = empresas.map((e, i) => ({
        label: e.nome,
        data: anos.map(a => e.historico?.[String(a)] ?? null),
        borderColor: PALETA[i % PALETA.length],
        backgroundColor: 'transparent',
        tension: 0.3,
        spanGaps: true
    }));
    charts.history.update();

    // B. Tabela comparativa por ano (com variação YoY)
    const thead = document.getElementById('history-thead-row');
    const tbody = document.getElementById('history-tbody');
    if (thead && tbody) {
        thead.innerHTML = `<th>Empresa</th>${anos.map(a => `<th>${a}</th>`).join('')}<th>CAGR</th>`;
        tbody.innerHTML = empresas.map(e => {
            const valores = anos.map(a => e.historico?.[String(a)] ?? null);
            const celulas = valores.map((v, idx) => {
                if (v === null) return '<td class="text-muted">—</td>';
                const anterior = idx > 0 ? valores[idx - 1] : null;
                let deltaHtml = '';
                if (anterior !== null && anterior > 0) {
                    const delta = ((v - anterior) / anterior) * 100;
                    const cor = delta >= 0 ? 'text-green' : 'text-red';
                    deltaHtml = ` <span class="yoy ${cor}">${delta >= 0 ? '+' : ''}${formatarNumero(delta, 1)}%</span>`;
                }
                return `<td>${formatarNumero(v)}${deltaHtml}</td>`;
            }).join('');
            const primeiro = valores.find(v => v !== null && v > 0);
            const ultimo = [...valores].reverse().find(v => v !== null && v > 0);
            let cagr = '—';
            if (primeiro && ultimo && anos.length > 1) {
                const n = anos.length - 1;
                const taxa = (Math.pow(ultimo / primeiro, 1 / n) - 1) * 100;
                cagr = `<span class="${taxa >= 0 ? 'text-green' : 'text-red'}">${formatarNumero(taxa, 1)}%</span>`;
            }
            return `<tr><td class="text-amber"><b>${e.ticker}</b></td>${celulas}<td>${cagr}</td></tr>`;
        }).join('');
    }
    const rotulo = document.getElementById('history-range-label');
    if (rotulo) rotulo.innerText = `${inicio}–${fim}`;

    // C. Linha do tempo de marcos cronológicos
    const timeline = document.getElementById('timeline-container');
    if (timeline) {
        const marcos = [];
        (estado.catalogo.empresas ?? []).forEach(e => {
            (e.marcos ?? []).forEach(m => {
                if (m.ano >= inicio && m.ano <= fim) marcos.push({ ...m, empresa: e.nome, ticker: e.ticker });
            });
        });
        marcos.sort((a, b) => b.ano - a.ano || a.empresa.localeCompare(b.empresa, 'pt-BR'));
        timeline.innerHTML = marcos.length ? marcos.map(m => `
            <div class="timeline-item">
                <span class="timeline-year">${m.ano}</span>
                <div class="timeline-body">
                    <span class="timeline-company">${m.ticker} · ${m.empresa}</span>
                    <p>${m.evento}</p>
                </div>
            </div>`).join('') : '<p class="text-muted" style="font-size:0.85rem;">Nenhum marco no período selecionado.</p>';
    }
}

// ---------------------------------------------------------------------------
// Utilidades
// ---------------------------------------------------------------------------

function formatarNumero(valor, casas) {
    if (typeof valor !== 'number' || Number.isNaN(valor)) return valor ?? '--';
    return valor.toLocaleString('pt-BR', casas !== undefined
        ? { minimumFractionDigits: casas, maximumFractionDigits: casas }
        : undefined);
}
