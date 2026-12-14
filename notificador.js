// Robô diário: lê o Supabase e envia ao Telegram as cobranças do dia.
// Também cria, para cada empréstimo ativo, a cobrança (mês) que acabou de vencer.

const TELEGRAM_TOKEN = (process.env.TELEGRAM_TOKEN || '').trim();
const TELEGRAM_CHAT_ID = (process.env.TELEGRAM_CHAT_ID || '').trim();
const SUPA_URL = (process.env.SUPA_URL || 'https://njxmkbottjywjggolott.supabase.co').trim();
const SUPA_KEY = (process.env.SUPA_KEY || '').trim();

// ─── Supabase ───────────────────────────────────────────────
async function sb(path, { method = 'GET', body, prefer } = {}) {
  const headers = { apikey: SUPA_KEY };
  // Chaves modernas sb_secret_* / sb_publishable_* não são JWT e devem ir apenas no header apikey
  if (!SUPA_KEY.startsWith('sb_')) headers.Authorization = `Bearer ${SUPA_KEY}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (prefer) headers.Prefer = prefer;
  const res = await fetch(`${SUPA_URL}/rest/v1/${path}`, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body)
  });
  const texto = await res.text();
  if (!res.ok) throw new Error(`Supabase ${method} ${path.split('?')[0]} -> ${res.status}: ${texto}`);
  return texto ? JSON.parse(texto) : [];
}

// O Supabase devolve no máximo 1000 linhas por consulta: busca em páginas.
async function sbTodas(tabela, filtro = '') {
  const linhas = [];
  for (let off = 0; ; off += 1000) {
    const pagina = await sb(`${tabela}?select=*${filtro}&order=id&limit=1000&offset=${off}`);
    linhas.push(...pagina);
    if (pagina.length < 1000) break;
  }
  return linhas;
}

// ─── Datas e formatação ─────────────────────────────────────
const r2 = v => Math.round((Number(v) || 0) * 100) / 100;
const brl = v => 'R$ ' + Number(v || 0).toLocaleString('pt-BR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const pad2 = n => String(n).padStart(2, '0');

function hojeEmBahia() {
  const partes = new Intl.DateTimeFormat('pt-BR', {
    timeZone: 'America/Bahia', day: '2-digit', month: '2-digit', year: 'numeric'
  }).formatToParts(new Date());
  const p = t => parseInt(partes.find(x => x.type === t).value, 10);
  return { dia: p('day'), mes: p('month'), ano: p('year') };
}
const ultimoDiaDoMes = (ano, mes) => new Date(Date.UTC(ano, mes, 0)).getUTCDate();

function addMes(ano, mes, n) {
  const t = ano * 12 + (mes - 1) + n;
  return { ano: Math.floor(t / 12), mes: (t % 12) + 1 };
}

// Dia do vencimento "efetivo" no mês: dia 31 vence no dia 30 (ou 28/29) em meses curtos.
const vencimentoNoMes = (diaCobranca, ano, mes) => Math.min(Number(diaCobranca), ultimoDiaDoMes(ano, mes));

// ─── Meses de cobrança (tabela emprestimo_meses) ────────────
// Alinhado com inicioCobrancaEmp() do index.html: preserva outubro/2026 para clientes
// importados da planilha (com meses anteriores a 2026-10 ou criado_em em outubro/2026).
function inicioCobrancaEmp(e, mesesDoEmp, hojeISO) {
  let inicioData = e.criado_em ? String(e.criado_em).slice(0, 10) : hojeISO;
  const primeiroMes = mesesDoEmp.length
    ? mesesDoEmp.map(m => String(m.competencia).slice(0, 7)).sort()[0]
    : '';
  if ((primeiroMes && primeiroMes < '2026-10') || inicioData.startsWith('2026-10')) {
    inicioData = '2026-10-01';
  }
  const retomado = e.retomado_em ? String(e.retomado_em).slice(0, 10) : '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(retomado) && (!inicioData || retomado > inicioData)) {
    inicioData = retomado;
  }
  return /^\d{4}-\d{2}-\d{2}$/.test(inicioData) ? inicioData : hojeISO;
}

// Garante que exista uma linha para cada vencimento ocorrido desde o início da cobrança
// até hoje (cobre dias em que o robô não rodou). Retorna Set dos IDs que ganharam meses novos.
async function garantirMeses(emprestimosAtivos, hoje) {
  const existentes = await sbTodas('emprestimo_meses');
  const porEmp = new Map();
  const chaves = new Set();
  for (const m of existentes) {
    if (!porEmp.has(m.emprestimo_id)) porEmp.set(m.emprestimo_id, []);
    porEmp.get(m.emprestimo_id).push(m);
    chaves.add(`${m.emprestimo_id}|${String(m.competencia).slice(0, 7)}`);
  }
  const hojeISO = `${hoje.ano}-${pad2(hoje.mes)}-${pad2(hoje.dia)}`;
  const novas = [];
  const idsAtualizados = new Set();

  for (const e of emprestimosAtivos) {
    if (e.congelado || !(r2(e.valor_cobranca) > 0)) continue;
    const mesesEmp = porEmp.get(e.id) || [];
    const totParc = (e.modalidade === 'PARCELADO' && Number(e.total_parcelas) > 0) ? Number(e.total_parcelas) : 0;
    if (totParc > 0 && mesesEmp.length >= totParc) continue;

    const inicioData = inicioCobrancaEmp(e, mesesEmp, hojeISO);
    let c = { ano: Number(inicioData.slice(0, 4)), mes: Number(inicioData.slice(5, 7)) };
    let criadasCli = 0;
    while (c.ano < hoje.ano || (c.ano === hoje.ano && c.mes <= hoje.mes)) {
      if (totParc > 0 && (mesesEmp.length + criadasCli) >= totParc) break;
      const dataVenc = `${c.ano}-${pad2(c.mes)}-${pad2(vencimentoNoMes(e.dia_cobranca, c.ano, c.mes))}`;
      const chave = `${e.id}|${c.ano}-${pad2(c.mes)}`;
      if (dataVenc >= inicioData && dataVenc <= hojeISO && !chaves.has(chave)) {
        novas.push({ emprestimo_id: e.id, competencia: `${c.ano}-${pad2(c.mes)}-01`, valor_devido: r2(e.valor_cobranca), valor_pago: 0 });
        chaves.add(chave);
        idsAtualizados.add(e.id);
        criadasCli++;
      }
      c = addMes(c.ano, c.mes, 1);
    }
  }

  if (novas.length) {
    await sb('emprestimo_meses?on_conflict=emprestimo_id,competencia', {
      method: 'POST', body: novas, prefer: 'resolution=ignore-duplicates,return=minimal'
    });
    console.log(`${novas.length} mês(es) de cobrança criado(s).`);
  }
  return idsAtualizados;
}

// "07/26 a 09/26, 11/26"
function textoMeses(comps) {
  const lista = comps.map(c => String(c).slice(0, 7)).sort();
  const curto = c => `${c.slice(5, 7)}/${c.slice(2, 4)}`;
  const saida = []; let i = 0;
  while (i < lista.length) {
    let j = i;
    while (j + 1 < lista.length) {
      const [y1, m1] = lista[j].split('-').map(Number), [y2, m2] = lista[j + 1].split('-').map(Number);
      if ((y2 * 12 + m2) - (y1 * 12 + m1) !== 1) break;
      j++;
    }
    saida.push(i === j ? curto(lista[i]) : `${curto(lista[i])} a ${curto(lista[j])}`);
    i = j + 1;
  }
  return saida.join(', ');
}

// ─── Empréstimos do dia ─────────────────────────────────────
// Devolve [{ identificacao, cobranca, atraso }] das cobranças que vencem hoje.
async function buscarEmprestimosHoje(hoje) {
  const venceHoje = dia => Number(dia) === hoje.dia || (hoje.dia === ultimoDiaDoMes(hoje.ano, hoje.mes) && Number(dia) > hoje.dia);

  const ativos = (await sbTodas('emprestimos', '&quitado=eq.false')).filter(e => !e.congelado);
  const doDia = ativos.filter(e => venceHoje(e.dia_cobranca));
  const competenciaHoje = `${hoje.ano}-${pad2(hoje.mes)}`;

  let temMeses = true, meses = [], idsComNovosMeses = new Set();
  try {
    idsComNovosMeses = await garantirMeses(ativos, hoje);
    meses = await sbTodas('emprestimo_meses');
  } catch (err) {
    // Se as tabelas novas ainda não existirem, o robô continua usando os campos de "emprestimos".
    temMeses = false;
    console.warn('Aviso: não foi possível usar a tabela emprestimo_meses. Usando saldo_devedor_juros.', err.message);
  }

  const sincronizarResumo = async (empId, emAberto, total) => {
    try {
      await sb(`emprestimos?id=eq.${empId}`, {
        method: 'PATCH', prefer: 'return=minimal',
        body: {
          saldo_devedor_juros: total,
          meses_em_atraso: textoMeses(emAberto.map(m => m.competencia)),
          pagamento_parcial: r2(emAberto.reduce((s, m) => s + Number(m.valor_pago), 0))
        }
      });
    } catch (err) { console.warn('Aviso: não atualizei o resumo do empréstimo', empId, err.message); }
  };

  // Sincroniza também empréstimos de outros dias que receberam meses retroativos hoje.
  if (temMeses && idsComNovosMeses.size) {
    const doDiaIds = new Set(doDia.map(e => e.id));
    for (const empId of idsComNovosMeses) {
      if (doDiaIds.has(empId)) continue;
      const emAberto = meses.filter(m => m.emprestimo_id === empId && r2(m.valor_devido - m.valor_pago) > 0.004);
      const total = r2(emAberto.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      await sincronizarResumo(empId, emAberto, total);
    }
  }

  const resultado = [];
  for (const e of doDia) {
    const totParc = (e.modalidade === 'PARCELADO' && Number(e.total_parcelas) > 0) ? Number(e.total_parcelas) : 0;
    let atraso, total, mesAtualPago = false, parcelaInfo = '';
    if (temMeses) {
      const doEmp = meses.filter(m => m.emprestimo_id === e.id).sort((a, b) => String(a.competencia).localeCompare(String(b.competencia)));
      const emAberto = doEmp.filter(m => r2(m.valor_devido - m.valor_pago) > 0.004);
      total = r2(emAberto.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      const idxHoje = doEmp.findIndex(m => String(m.competencia).slice(0, 7) === competenciaHoje);
      const linhaHoje = idxHoje >= 0 ? doEmp[idxHoje] : null;
      // Mantém os campos de resumo da tabela "emprestimos" em dia.
      await sincronizarResumo(e.id, emAberto, total);
      // Se for parcelado e todas as parcelas já foram geradas antes deste mês, não há nova cobrança hoje.
      if (totParc > 0 && !linhaHoje && doEmp.length >= totParc) continue;
      if (totParc > 0 && idxHoje >= 0) parcelaInfo = ` (${idxHoje + 1}/${totParc})`;
      mesAtualPago = !!linhaHoje && r2(linhaHoje.valor_devido - linhaHoje.valor_pago) <= 0.004;
      // Atraso = o que ficou de meses ANTERIORES (a cobrança de hoje já aparece no valor principal).
      atraso = r2(emAberto.filter(m => String(m.competencia).slice(0, 7) < competenciaHoje)
                          .reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
    } else {
      atraso = r2(e.saldo_devedor_juros);
      total = r2(atraso + Number(e.valor_cobranca));
    }
    resultado.push({ identificacao: e.identificacao, capital: Number(e.capital), cobranca: Number(e.valor_cobranca), atraso, total, mesAtualPago, parcelaInfo });
  }
  return resultado.sort((a, b) => a.identificacao.localeCompare(b.identificacao, 'pt-BR'));
}

// ─── Aluguéis ───────────────────────────────────────────────
// Devolve { hoje: [...], atrasados: [...] }.
//  hoje      = aluguéis ativos que vencem hoje (com a marca "pago" se já foi dada baixa no mês)
//  atrasados = aluguéis ativos cujo vencimento deste mês já passou e ainda não tiveram baixa
async function buscarAlugueis(hoje) {
  const competencia = `${hoje.ano}-${pad2(hoje.mes)}`;
  const imoveis = await sb('imoveis?select=*&order=id');
  const pagos = await sb(`alug_pags?select=imovel_id,mes,pago&mes=eq.${competencia}&pago=eq.true`);
  const pagoNoMes = new Set(pagos.map(p => p.imovel_id));
  const venceHoje = dia => Number(dia) === hoje.dia || (hoje.dia === ultimoDiaDoMes(hoje.ano, hoje.mes) && Number(dia) > hoje.dia);

  const ativos = imoveis.filter(i => i.ativo !== false && String(i.inicio).slice(0, 7) <= competencia);
  const porNome = (a, b) => a.inq.localeCompare(b.inq, 'pt-BR');
  const lista = ativos.filter(i => venceHoje(i.dia)).map(i => ({ ...i, pago: pagoNoMes.has(i.id) })).sort(porNome);
  const atrasados = ativos
    .filter(i => vencimentoNoMes(i.dia, hoje.ano, hoje.mes) < hoje.dia && !pagoNoMes.has(i.id))
    .map(i => ({ ...i, venceu: vencimentoNoMes(i.dia, hoje.ano, hoje.mes) }))
    .sort((a, b) => a.venceu - b.venceu || porNome(a, b));
  return { hoje: lista, atrasados };
}

// ─── Mensagem ───────────────────────────────────────────────
function montarMensagem(hoje, emprestimos, alugueis) {
  // Texto simples (sem parse_mode): nenhum caractere do nome pode quebrar a API do Telegram.
  let m = `📅 Cobranças de Hoje (${pad2(hoje.dia)}/${pad2(hoje.mes)}/${hoje.ano})\n\n`;
  let itens = 0;

  if (emprestimos.length) {
    m += `💰 EMPRÉSTIMOS QUE VENCEM HOJE:\n`;
    emprestimos.forEach(e => {
      m += `- ${e.identificacao}\n`;
      m += `   Capital: ${brl(e.capital)}\n`;
      m += `   Parcela do mês${e.parcelaInfo || ''}: ${brl(e.cobranca)}${e.mesAtualPago ? ' (já paga)' : ''}\n`;
      m += `   Total devendo (com esta parcela): ${brl(e.total)}`;
      if (e.atraso > 0) m += ` (atrasado de meses anteriores: ${brl(e.atraso)})`;
      m += `\n`;
      itens++;
    });
    m += `\n`;
  }

  if (alugueis.hoje.length) {
    m += `🏠 ALUGUÉIS QUE VENCEM HOJE:\n`;
    alugueis.hoje.forEach(i => {
      m += `- ${i.inq} (${i.endereco}): ${brl(i.valor)}${i.pago ? ' - já pago' : ''}\n`;
      itens++;
    });
    m += `\n`;
  }

  if (alugueis.atrasados.length) {
    const soma = r2(alugueis.atrasados.reduce((s, i) => s + Number(i.valor), 0));
    m += `⚠️ ALUGUÉIS ATRASADOS EM ${pad2(hoje.mes)}/${hoje.ano} (sem baixa):\n`;
    alugueis.atrasados.forEach(i => {
      m += `- ${i.inq} (${i.endereco}): ${brl(i.valor)} - venceu dia ${pad2(i.venceu)}\n`;
      itens++;
    });
    m += `Total atrasado no mês: ${brl(soma)}\n\n`;
  }

  if (itens === 0) m += `Nenhuma cobrança agendada para hoje.`;
  return m.trimEnd();
}

// O Telegram aceita até 4096 caracteres por mensagem: divide em blocos por linha se precisar.
function dividir(texto, max = 3800) {
  if (texto.length <= max) return [texto];
  const blocos = []; let atual = '';
  for (const linha of texto.split('\n')) {
    if ((atual + '\n' + linha).length > max && atual) { blocos.push(atual); atual = linha; }
    else atual = atual ? atual + '\n' + linha : linha;
  }
  if (atual) blocos.push(atual);
  return blocos;
}

// ─── Principal ──────────────────────────────────────────────
async function run() {
  console.log('Iniciando a leitura da base de dados...');
  if (!TELEGRAM_TOKEN || !TELEGRAM_CHAT_ID) {
    console.error('ERRO: As chaves do Telegram não foram encontradas no GitHub Secrets!');
    process.exit(1);
  }
  if (!SUPA_KEY) {
    console.error('ERRO: A chave SUPA_KEY não foi encontrada no GitHub Secrets!');
    process.exit(1);
  }

  const hoje = hojeEmBahia();
  const emprestimos = await buscarEmprestimosHoje(hoje);
  const alugueis = await buscarAlugueis(hoje);
  const mensagem = montarMensagem(hoje, emprestimos, alugueis);

  // Não imprime o conteúdo da mensagem para não expor dados de clientes nos logs públicos do Actions
  console.log(`Mensagem gerada (${emprestimos.length} empréstimo(s) hoje, ${alugueis.hoje.length} aluguel(is) hoje, ${alugueis.atrasados.length} aluguel(is) atrasado(s)). Enviando para o Telegram...`);

  for (const parte of dividir(mensagem)) {
    const response = await fetch(`https://api.telegram.org/bot${TELEGRAM_TOKEN}/sendMessage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chat_id: TELEGRAM_CHAT_ID, text: parte })
    });
    const data = await response.json();
    if (!data.ok) {
      console.error('ERRO DO TELEGRAM:', data.description);
      process.exit(1); // Faz a rotina falhar no GitHub para podermos ver o erro
    }
  }
  console.log('Mensagem enviada com sucesso ao Telegram!');
}

run().catch(err => {
  console.error('Erro fatal do sistema:', err);
  process.exit(1);
});
