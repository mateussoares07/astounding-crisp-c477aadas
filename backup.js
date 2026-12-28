// Backup semanal automático: lê todas as tabelas do Supabase (somente leitura)
// e envia um arquivo JSON completo para o Telegram.

const TELEGRAM_TOKEN = (process.env.TELEGRAM_TOKEN || '').trim();
const TELEGRAM_CHAT_ID = (process.env.TELEGRAM_CHAT_ID || '').trim();
const SUPA_URL = (process.env.SUPA_URL || 'https://njxmkbottjywjggolott.supabase.co').trim();
const SUPA_KEY = (process.env.SUPA_KEY || '').trim();

const TABELAS = [
  'emprestimos',
  'emprestimo_meses',
  'emprestimo_pagamentos',
  'imoveis',
  'alug_pags',
  'boletos',
  'notas_fiscais',
  'nota_fiscal_itens',
  'boleto_fornecedores',
  'boleto_empresas',
  'contas_consumo',
  'contas_unidades',
  'sync_logs'
];

// ─── Supabase (somente leitura) ─────────────────────────────
async function sb(path) {
  const headers = { apikey: SUPA_KEY };
  // Chaves modernas sb_secret_* / sb_publishable_* não são JWT e devem ir apenas no header apikey
  if (!SUPA_KEY.startsWith('sb_')) headers.Authorization = `Bearer ${SUPA_KEY}`;
  const res = await fetch(`${SUPA_URL}/rest/v1/${path}`, {
    method: 'GET',
    headers
  });
  const texto = await res.text();
  if (!res.ok) throw new Error(`Supabase GET ${path.split('?')[0]} -> ${res.status}: ${texto}`);
  return texto ? JSON.parse(texto) : [];
}

async function sbTodas(tabela) {
  const linhas = [];
  for (let off = 0; ; off += 1000) {
    const pagina = await sb(`${tabela}?select=*&order=id&limit=1000&offset=${off}`);
    linhas.push(...pagina);
    if (pagina.length < 1000) break;
  }
  return linhas;
}

// ─── Data no fuso America/Bahia ─────────────────────────────
const pad2 = n => String(n).padStart(2, '0');

function hojeEmBahia() {
  const partes = new Intl.DateTimeFormat('pt-BR', {
    timeZone: 'America/Bahia', day: '2-digit', month: '2-digit', year: 'numeric'
  }).formatToParts(new Date());
  const p = t => parseInt(partes.find(x => x.type === t).value, 10);
  return { dia: p('day'), mes: p('month'), ano: p('year') };
}

// ─── Principal ──────────────────────────────────────────────
async function run() {
  console.log('Iniciando geração do backup semanal...');
  if (!TELEGRAM_TOKEN || !TELEGRAM_CHAT_ID) {
    console.error('ERRO: As chaves do Telegram não foram encontradas no GitHub Secrets!');
    process.exit(1);
  }
  if (!SUPA_KEY) {
    console.error('ERRO: A chave SUPA_KEY não foi encontrada no GitHub Secrets!');
    process.exit(1);
  }

  const hoje = hojeEmBahia();
  const dataISO = `${hoje.ano}-${pad2(hoje.mes)}-${pad2(hoje.dia)}`;
  const dataBR = `${pad2(hoje.dia)}/${pad2(hoje.mes)}/${hoje.ano}`;

  const dados = {};
  const totais = {};
  for (const tabela of TABELAS) {
    const linhas = await sbTodas(tabela);
    dados[tabela] = linhas;
    totais[tabela] = linhas.length;
  }

  const totalGeral = Object.values(totais).reduce((s, n) => s + n, 0);
  const ativos = dados.emprestimos.filter(e => !e.quitado).length;
  const quitados = dados.emprestimos.length - ativos;
  const bolPend = dados.boletos.filter(b => b.status !== 'PAGO').length;
  const bolPagos = dados.boletos.length - bolPend;
  const consPend = dados.contas_consumo.filter(c => c.status === 'PENDENTE').length;
  const consPagas = dados.contas_consumo.length - consPend;

  const payload = {
    sistema: 'Gestão Financeira (Empréstimos, Aluguéis, Boletos, Notas Fiscais e Água/Luz)',
    versao_backup: 4,
    gerado_em: new Date().toISOString(),
    data_bahia: dataISO,
    totais,
    tabelas: dados
  };

  const jsonStr = JSON.stringify(payload, null, 2);
  const nomeArquivo = `backup-gestao-financeira-${dataISO}.json`;

  const legenda = [
    `📦 Backup semanal — ${dataBR}`,
    '',
    `💰 Empréstimos: ${totais.emprestimos} (ativos: ${ativos}, quitados: ${quitados})`,
    `📅 Meses de empréstimos: ${totais.emprestimo_meses}`,
    `💵 Pagamentos de empréstimos: ${totais.emprestimo_pagamentos}`,
    `🏠 Imóveis: ${totais.imoveis}`,
    `🧾 Pagamentos de aluguéis: ${totais.alug_pags}`,
    `📄 Boletos: ${totais.boletos} (pendentes: ${bolPend}, pagos: ${bolPagos})`,
    `🧾 Notas Fiscais: ${totais.notas_fiscais} (${totais.nota_fiscal_itens} itens de materiais)`,
    `💡💧 Água e Luz: ${totais.contas_consumo} (pendentes: ${consPend}, pagas/quitadas: ${consPagas}) · ${totais.contas_unidades} unidades`,
    '',
    'Guarde este arquivo em local seguro.'
  ].join('\n');

  console.log(`Backup montado (${totalGeral} registros no total). Enviando para o Telegram...`);

  const form = new FormData();
  form.append('chat_id', TELEGRAM_CHAT_ID);
  form.append('caption', legenda);
  form.append('document', new Blob([jsonStr], { type: 'application/json' }), nomeArquivo);

  const response = await fetch(`https://api.telegram.org/bot${TELEGRAM_TOKEN}/sendDocument`, {
    method: 'POST',
    body: form
  });
  const data = await response.json();
  if (!response.ok || !data.ok) {
    console.error('ERRO DO TELEGRAM:', data.description || response.statusText);
    process.exit(1);
  }

  console.log('Backup enviado com sucesso ao Telegram!');
}

run().catch(err => {
  console.error('Erro fatal ao gerar backup:', err.message || err);
  process.exit(1);
});
