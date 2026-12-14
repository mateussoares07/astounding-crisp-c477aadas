// Robô diário: lê o Supabase e envia ao Telegram as cobranças do dia (manhã e fim do dia)
// com links 1-toque para cobrança no WhatsApp (wa.me).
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
  if (!res.ok) {
    let detalhe = `status ${res.status}`;
    try {
      const j = JSON.parse(texto);
      if (j && (j.code || j.message)) detalhe = `${res.status} (${j.code || 'erro'}: ${String(j.message || '').slice(0, 120)})`;
    } catch { /* mantém apenas o código HTTP para não vazar dados nos logs públicos */ }
    throw new Error(`Supabase ${method} ${path.split('?')[0]} -> ${detalhe}`);
  }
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

// ─── Datas, formatação e WhatsApp (wa.me) ───────────────────
const NOMES_MESES = ['Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho', 'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro'];
const r2 = v => Math.round((Number(v) || 0) * 100) / 100;
const brl = v => 'R$ ' + Number(v || 0).toLocaleString('pt-BR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const pad2 = n => String(n).padStart(2, '0');

function mesLabel(comp) {
  const [y, m] = String(comp || '').split('-');
  const idx = Number(m) - 1;
  return (idx >= 0 && idx < 12) ? `${NOMES_MESES[idx]}/${y}` : String(comp || '');
}

function escHtml(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function splitIdent(s) {
  s = String(s || '');
  const i = s.indexOf(' - ');
  return i < 0 ? { nome: s.trim(), resp: '' } : { nome: s.slice(0, i).trim(), resp: s.slice(i + 3).trim() };
}

function hojeEmBahia(agora = new Date()) {
  const partes = new Intl.DateTimeFormat('pt-BR', {
    timeZone: 'America/Bahia',
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
    hour: '2-digit',
    hour12: false
  }).formatToParts(agora);
  const p = t => parseInt(partes.find(x => x.type === t).value, 10);
  return { dia: p('day'), mes: p('month'), ano: p('year'), hora: p('hour') % 24 };
}

function resolverTurno(hoje, envTurno = process.env.TURNO) {
  const t = String(envTurno || '').trim().toLowerCase();
  if (t === 'manha' || t === 'fim_do_dia') return t;
  return hoje.hora >= 15 ? 'fim_do_dia' : 'manha';
}

const ultimoDiaDoMes = (ano, mes) => new Date(Date.UTC(ano, mes, 0)).getUTCDate();

function addMes(ano, mes, n) {
  const t = ano * 12 + (mes - 1) + n;
  return { ano: Math.floor(t / 12), mes: (t % 12) + 1 };
}

// Dia do vencimento "efetivo" no mês: dia 31 vence no dia 30 (ou 28/29) em meses curtos.
const vencimentoNoMes = (diaCobranca, ano, mes) => Math.min(Number(diaCobranca), ultimoDiaDoMes(ano, mes));

function normalizarTelefoneWA(telefone) {
  let d = String(telefone || '').replace(/\D/g, '').replace(/^0+/, '');
  if (!d) return '';
  if (d.length === 10 || d.length === 11) d = '55' + d;
  if (d.length < 12 || d.length > 15) return '';
  return d;
}

function linkWhatsApp(telefone, texto) {
  const num = normalizarTelefoneWA(telefone);
  if (!num) return '';
  return `https://wa.me/${num}?text=${encodeURIComponent(texto)}`;
}

// Textos prontos para cobrança 1-toque (e reutilizáveis futuramente na API Oficial da Meta)
function montarMensagemWhatsAppEmp(e, hoje, { atrasadoNoMes = false } = {}) {
  const { nome, resp } = splitIdent(e.identificacao);
  const saudacao = resp ? 'Olá! Tudo bem?' : `Olá, ${nome}! Tudo bem?`;
  const ref = resp ? ` de ${nome}` : '';

  if (atrasadoNoMes) {
    const compMes = `${hoje.ano}-${pad2(hoje.mes)}-01`;
    const dia2 = pad2(e.venceu || e.dia_cobranca || 1);
    const valMes = e.restanteMes > 0.004 ? e.restanteMes : e.cobranca;
    let msg = `${saudacao} Passando para lembrar da pendência${ref} de ${mesLabel(compMes)} (vencimento dia ${dia2}), no valor de ${brl(valMes)}.`;
    if (e.atrasoAnterior > 0.004) {
      const mesesTxt = e.mesesAtrasoAnterior ? ` (${e.mesesAtrasoAnterior})` : '';
      msg += ` Com os meses anteriores${mesesTxt}, o total em aberto está em ${brl(e.total)}.`;
    }
    return msg;
  }

  const dataCurta = `${pad2(hoje.dia)}/${pad2(hoje.mes)}`;
  const valorHoje = e.restanteHoje > 0.004 ? e.restanteHoje : e.cobranca;
  const assunto = e.modalidade === 'PARCELADO'
    ? `da parcela${e.parcelaInfo || ''}${ref} com vencimento hoje (${dataCurta})`
    : `do vencimento de hoje (${dataCurta})${ref}`;
  let msg = `${saudacao} Passando para lembrar ${assunto}, no valor de ${brl(valorHoje)}.`;
  if (e.atraso > 0.004) {
    const mesesTxt = e.mesesAtrasoAnterior ? ` (${e.mesesAtrasoAnterior})` : '';
    msg += ` Com os meses anteriores${mesesTxt}, o total em aberto está em ${brl(e.total)}.`;
  }
  return msg;
}

function montarMensagemWhatsAppAlug(imovel, hoje, { atrasado = false } = {}) {
  const nome = String(imovel.inq || '').trim();
  const end = String(imovel.endereco || '').trim();
  const local = end ? ` (${end})` : '';
  const saudacao = nome ? `Olá, ${nome}! Tudo bem?` : 'Olá! Tudo bem?';
  if (atrasado) {
    const diaVenc = `${pad2(imovel.venceu)}/${pad2(hoje.mes)}`;
    return `${saudacao} Passando para lembrar do aluguel${local} que venceu dia ${diaVenc}, no valor de ${brl(imovel.valor)}, que ainda consta em aberto.`;
  }
  const dataCurta = `${pad2(hoje.dia)}/${pad2(hoje.mes)}`;
  return `${saudacao} Passando para lembrar do aluguel${local} com vencimento hoje (${dataCurta}), no valor de ${brl(imovel.valor)}.`;
}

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

// ─── Empréstimos (vencem hoje + atrasados do mês atual) ─────
// Regra idêntica à de Aluguéis:
//  hoje      = empréstimos ativos (não congelados) que vencem hoje
//  atrasados = empréstimos ativos (não congelados) cujo vencimento NESTE MÊS já passou (< hoje.dia) e a competência atual está sem baixa
async function buscarEmprestimos(hoje) {
  const venceHoje = dia => Number(dia) === hoje.dia || (hoje.dia === ultimoDiaDoMes(hoje.ano, hoje.mes) && Number(dia) > hoje.dia);

  const ativos = (await sbTodas('emprestimos', '&quitado=eq.false')).filter(e => !e.congelado);
  const doDia = ativos.filter(e => venceHoje(e.dia_cobranca));
  const doDiaIds = new Set(doDia.map(e => e.id));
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
    for (const empId of idsComNovosMeses) {
      if (doDiaIds.has(empId)) continue;
      const emAberto = meses.filter(m => m.emprestimo_id === empId && r2(m.valor_devido - m.valor_pago) > 0.004);
      const total = r2(emAberto.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      await sincronizarResumo(empId, emAberto, total);
    }
  }

  const listaHoje = [];
  for (const e of doDia) {
    const totParc = (e.modalidade === 'PARCELADO' && Number(e.total_parcelas) > 0) ? Number(e.total_parcelas) : 0;
    let atraso, total, mesAtualPago = false, parcelaInfo = '', restanteHoje = r2(e.valor_cobranca), pagoHoje = 0, mesesAtrasoAnterior = '';
    if (temMeses) {
      const doEmp = meses.filter(m => m.emprestimo_id === e.id).sort((a, b) => String(a.competencia).localeCompare(String(b.competencia)));
      const emAberto = doEmp.filter(m => r2(m.valor_devido - m.valor_pago) > 0.004);
      total = r2(emAberto.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      const idxHoje = doEmp.findIndex(m => String(m.competencia).slice(0, 7) === competenciaHoje);
      const linhaHoje = idxHoje >= 0 ? doEmp[idxHoje] : null;
      await sincronizarResumo(e.id, emAberto, total);
      if (totParc > 0 && !linhaHoje && doEmp.length >= totParc) continue;
      if (totParc > 0 && idxHoje >= 0) parcelaInfo = ` (${idxHoje + 1}/${totParc})`;
      if (linhaHoje) {
        pagoHoje = r2(linhaHoje.valor_pago);
        restanteHoje = r2(Math.max(0, linhaHoje.valor_devido - linhaHoje.valor_pago));
        mesAtualPago = restanteHoje <= 0.004;
      }
      const anteriores = emAberto.filter(m => String(m.competencia).slice(0, 7) < competenciaHoje);
      atraso = r2(anteriores.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      mesesAtrasoAnterior = textoMeses(anteriores.map(m => m.competencia));
    } else {
      atraso = r2(e.saldo_devedor_juros);
      total = r2(atraso + Number(e.valor_cobranca));
    }
    const item = {
      id: e.id,
      identificacao: e.identificacao,
      telefone: e.telefone || '',
      modalidade: e.modalidade || 'JUROS_SIMPLES',
      dia_cobranca: Number(e.dia_cobranca),
      capital: Number(e.capital),
      cobranca: Number(e.valor_cobranca),
      pagoHoje,
      restanteHoje,
      atraso,
      mesesAtrasoAnterior,
      total,
      mesAtualPago,
      parcelaInfo
    };
    item.mensagemWhatsApp = montarMensagemWhatsAppEmp(item, hoje);
    item.whatsappUrl = linkWhatsApp(item.telefone, item.mensagemWhatsApp);
    listaHoje.push(item);
  }
  listaHoje.sort((a, b) => a.identificacao.localeCompare(b.identificacao, 'pt-BR'));

  // Empréstimos atrasados APENAS DO MÊS ATUAL (dia efetivo no mês já passou e competência atual em aberto).
  const listaAtrasados = [];
  for (const e of ativos) {
    if (doDiaIds.has(e.id)) continue;
    const venceu = vencimentoNoMes(e.dia_cobranca, hoje.ano, hoje.mes);
    if (venceu >= hoje.dia) continue;

    let restanteMes = 0, total = 0, atrasoAnterior = 0, mesesAtrasoAnterior = '';
    if (temMeses) {
      const doEmp = meses.filter(m => m.emprestimo_id === e.id).sort((a, b) => String(a.competencia).localeCompare(String(b.competencia)));
      const linhaMes = doEmp.find(m => String(m.competencia).slice(0, 7) === competenciaHoje);
      if (!linhaMes) continue;
      restanteMes = r2(linhaMes.valor_devido - linhaMes.valor_pago);
      if (restanteMes <= 0.004) continue;
      const emAberto = doEmp.filter(m => r2(m.valor_devido - m.valor_pago) > 0.004);
      total = r2(emAberto.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      const anteriores = emAberto.filter(m => String(m.competencia).slice(0, 7) < competenciaHoje);
      atrasoAnterior = r2(anteriores.reduce((s, m) => s + (m.valor_devido - m.valor_pago), 0));
      mesesAtrasoAnterior = textoMeses(anteriores.map(m => m.competencia));
    } else {
      total = r2(e.saldo_devedor_juros);
      restanteMes = Math.min(total, r2(e.valor_cobranca));
      if (restanteMes <= 0.004) continue;
      atrasoAnterior = r2(Math.max(0, total - restanteMes));
    }

    const item = {
      id: e.id,
      identificacao: e.identificacao,
      telefone: e.telefone || '',
      modalidade: e.modalidade || 'JUROS_SIMPLES',
      dia_cobranca: Number(e.dia_cobranca),
      venceu,
      capital: Number(e.capital),
      cobranca: Number(e.valor_cobranca),
      restanteMes,
      atrasoAnterior,
      mesesAtrasoAnterior,
      total
    };
    item.mensagemWhatsApp = montarMensagemWhatsAppEmp(item, hoje, { atrasadoNoMes: true });
    item.whatsappUrl = linkWhatsApp(item.telefone, item.mensagemWhatsApp);
    listaAtrasados.push(item);
  }
  listaAtrasados.sort((a, b) => (a.venceu - b.venceu) || a.identificacao.localeCompare(b.identificacao, 'pt-BR'));

  return { hoje: listaHoje, atrasados: listaAtrasados };
}

// ─── Aluguéis ───────────────────────────────────────────────
// Devolve { hoje: [...], atrasados: [...] }.
//  hoje      = aluguéis ativos que vencem hoje (com a marca "pago" se já foi dada baixa no mês)
//  atrasados = aluguéis ativos cujo vencimento deste mês já passou e ainda não tiveram baixa
async function buscarAlugueis(hoje) {
  const competencia = `${hoje.ano}-${pad2(hoje.mes)}`;
  const imoveis = await sbTodas('imoveis');
  const pagos = await sb(`alug_pags?select=imovel_id,mes,pago&mes=eq.${competencia}&pago=eq.true`);
  const pagoNoMes = new Set(pagos.map(p => p.imovel_id));
  const venceHoje = dia => Number(dia) === hoje.dia || (hoje.dia === ultimoDiaDoMes(hoje.ano, hoje.mes) && Number(dia) > hoje.dia);

  const ativos = imoveis.filter(i => i.ativo !== false && String(i.inicio).slice(0, 7) <= competencia);
  const porNome = (a, b) => String(a.inq || '').localeCompare(String(b.inq || ''), 'pt-BR');

  const lista = ativos
    .filter(i => venceHoje(i.dia))
    .map(i => {
      const item = { ...i, pago: pagoNoMes.has(i.id) };
      item.mensagemWhatsApp = montarMensagemWhatsAppAlug(item, hoje, { atrasado: false });
      item.whatsappUrl = linkWhatsApp(item.telefone, item.mensagemWhatsApp);
      return item;
    })
    .sort(porNome);

  const atrasados = ativos
    .filter(i => vencimentoNoMes(i.dia, hoje.ano, hoje.mes) < hoje.dia && !pagoNoMes.has(i.id))
    .map(i => {
      const item = { ...i, venceu: vencimentoNoMes(i.dia, hoje.ano, hoje.mes) };
      item.mensagemWhatsApp = montarMensagemWhatsAppAlug(item, hoje, { atrasado: true });
      item.whatsappUrl = linkWhatsApp(item.telefone, item.mensagemWhatsApp);
      return item;
    })
    .sort((a, b) => a.venceu - b.venceu || porNome(a, b));

  return { hoje: lista, atrasados };
}

// ─── Mensagem HTML compacta para Telegram ───────────────────
function linkWaHtml(url) {
  return url ? `<a href="${escHtml(url)}">💬 WhatsApp</a>` : '<i>(sem tel.)</i>';
}

function linhaEmprestimoHoje(e) {
  const rotulo = e.modalidade === 'PARCELADO' ? `Parcela${e.parcelaInfo || ''}` : 'Juros';
  const valTxt = e.mesAtualPago
    ? `${brl(e.cobranca)} (pago)`
    : (e.pagoHoje > 0.004 ? `${brl(e.restanteHoje)} restante` : brl(e.cobranca));
  const extra = (!e.mesAtualPago && e.atraso > 0.004)
    ? ` (total ${brl(e.total)})`
    : '';
  const acao = e.mesAtualPago ? '' : ` · ${linkWaHtml(e.whatsappUrl)}`;
  return `• <b>${escHtml(e.identificacao)}</b> — ${escHtml(rotulo)}: ${valTxt}${extra}${acao}`;
}

function linhaEmprestimoAtrasado(e) {
  const extra = e.atrasoAnterior > 0.004 ? ` (total ${brl(e.total)})` : '';
  return `• <b>${escHtml(e.identificacao)}</b> — dia ${pad2(e.venceu)} · ${brl(e.restanteMes)}${extra} · ${linkWaHtml(e.whatsappUrl)}`;
}

function linhaAluguelHoje(i) {
  const status = i.pago ? ' — já pago' : ` · ${linkWaHtml(i.whatsappUrl)}`;
  return `• <b>${escHtml(i.inq)}</b> (${escHtml(i.endereco)}) — ${brl(i.valor)}${status}`;
}

function linhaAluguelAtrasado(i) {
  return `• <b>${escHtml(i.inq)}</b> (${escHtml(i.endereco)}) — dia ${pad2(i.venceu)} · ${brl(i.valor)} · ${linkWaHtml(i.whatsappUrl)}`;
}

// Monta lista de linhas ('' marca quebra entre seções) para layout limpo e compacto no celular.
function montarMensagem(hoje, emprestimos, alugueis, turno = 'manha') {
  const empHoje = Array.isArray(emprestimos) ? emprestimos : (emprestimos.hoje || []);
  const empAtrasados = Array.isArray(emprestimos) ? [] : (emprestimos.atrasados || []);
  const dataBR = `${pad2(hoje.dia)}/${pad2(hoje.mes)}/${hoje.ano}`;
  const mesAno = `${pad2(hoje.mes)}/${hoje.ano}`;
  const linhas = [];

  if (turno === 'fim_do_dia') {
    const empPendentes = empHoje.filter(e => !e.mesAtualPago);
    const alugPendentes = alugueis.hoje.filter(i => !i.pago);
    const totalPrevistoHoje = empHoje.length + alugueis.hoje.length;

    linhas.push(`🌇 <b>Fechamento de Hoje (${dataBR}) — Pendentes</b>`);

    if (empPendentes.length) {
      linhas.push('', `💰 <b>EMPRÉSTIMOS DE HOJE (${empPendentes.length}):</b>`);
      for (const e of empPendentes) linhas.push(linhaEmprestimoHoje(e));
    }

    if (alugPendentes.length) {
      linhas.push('', `🏠 <b>ALUGUÉIS DE HOJE (${alugPendentes.length}):</b>`);
      for (const i of alugPendentes) linhas.push(linhaAluguelHoje(i));
    }

    if (!empPendentes.length && !alugPendentes.length) {
      linhas.push('', totalPrevistoHoje > 0
        ? '✅ Todas as cobranças de hoje já foram pagas!'
        : 'Nenhuma cobrança prevista para hoje.');
    }

    return linhas;
  }

  // Turno da manhã: cobranças de hoje + atrasados do mês atual (empréstimos e aluguéis).
  linhas.push(`☀️ <b>Cobranças de Hoje (${dataBR}) — Manhã</b>`);
  let itens = 0;

  if (empHoje.length) {
    linhas.push('', `💰 <b>EMPRÉSTIMOS QUE VENCEM HOJE (${empHoje.length}):</b>`);
    for (const e of empHoje) { linhas.push(linhaEmprestimoHoje(e)); itens++; }
  }

  if (empAtrasados.length) {
    const somaEmp = r2(empAtrasados.reduce((s, e) => s + Number(e.restanteMes), 0));
    linhas.push('', `⚠️ <b>EMPRÉSTIMOS ATRASADOS EM ${mesAno} (${empAtrasados.length}):</b>`);
    for (const e of empAtrasados) { linhas.push(linhaEmprestimoAtrasado(e)); itens++; }
    linhas.push(`<b>Total atrasado no mês (empréstimos):</b> ${brl(somaEmp)}`);
  }

  if (alugueis.hoje.length) {
    linhas.push('', `🏠 <b>ALUGUÉIS QUE VENCEM HOJE (${alugueis.hoje.length}):</b>`);
    for (const i of alugueis.hoje) { linhas.push(linhaAluguelHoje(i)); itens++; }
  }

  if (alugueis.atrasados.length) {
    const somaAlug = r2(alugueis.atrasados.reduce((s, i) => s + Number(i.valor), 0));
    linhas.push('', `⚠️ <b>ALUGUÉIS ATRASADOS EM ${mesAno} (${alugueis.atrasados.length}):</b>`);
    for (const i of alugueis.atrasados) { linhas.push(linhaAluguelAtrasado(i)); itens++; }
    linhas.push(`<b>Total atrasado no mês (aluguéis):</b> ${brl(somaAlug)}`);
  }

  if (itens === 0) linhas.push('', 'Nenhuma cobrança agendada para hoje.');
  return linhas;
}

function tamanhoVisivel(html) {
  return String(html)
    .replace(/<[^>]+>/g, '')
    .replace(/&(?:amp|lt|gt|quot);/g, 'x')
    .length;
}

function contarEntidades(html) {
  return (String(html).match(/<(?:b|i|a\b)/g) || []).length;
}

// Divide respeitando os limites reais da API do Telegram (4096 chars visíveis e 100 entidades)
// sem jamais quebrar tags HTML nem deixar cabeçalho órfão.
function dividirBlocos(linhas, maxVisivel = 3600, maxEntidades = 85) {
  const partes = [];
  let atual = '';
  let visAtual = 0;
  let entAtual = 0;

  for (const l of linhas) {
    if (!atual && l === '') continue;
    const ehCabecalho = l.endsWith(':</b>');
    const visL = tamanhoVisivel(l) + (atual ? 1 : 0);
    const entL = contarEntidades(l);
    const limiteVis = ehCabecalho ? maxVisivel - 250 : maxVisivel;
    const limiteEnt = ehCabecalho ? maxEntidades - 6 : maxEntidades;

    if (atual && (visAtual + visL > limiteVis || entAtual + entL > limiteEnt)) {
      partes.push(atual.trimEnd());
      atual = l === '' ? '' : l;
      visAtual = atual ? tamanhoVisivel(atual) : 0;
      entAtual = atual ? contarEntidades(atual) : 0;
    } else {
      atual = atual ? `${atual}\n${l}` : l;
      visAtual += visL;
      entAtual += entL;
    }
  }
  if (atual.trim()) partes.push(atual.trimEnd());
  return partes;
}

// ─── Principal ──────────────────────────────────────────────
async function run() {
  if (!TELEGRAM_TOKEN || !TELEGRAM_CHAT_ID) {
    console.error('ERRO: As chaves do Telegram não foram encontradas no GitHub Secrets!');
    process.exit(1);
  }
  if (!SUPA_KEY) {
    console.error('ERRO: A chave SUPA_KEY não foi encontrada no GitHub Secrets!');
    process.exit(1);
  }

  const hoje = hojeEmBahia();
  const turno = resolverTurno(hoje);
  console.log(`Iniciando leitura da base de dados (turno: ${turno})...`);

  const emprestimos = await buscarEmprestimos(hoje);
  const alugueis = await buscarAlugueis(hoje);
  const linhas = montarMensagem(hoje, emprestimos, alugueis, turno);
  const partes = dividirBlocos(linhas);

  const empPend = emprestimos.hoje.filter(e => !e.mesAtualPago).length;
  const alugPend = alugueis.hoje.filter(i => !i.pago).length;

  // Não imprime o conteúdo da mensagem nem links para não expor dados de clientes nos logs públicos do Actions
  console.log(`Mensagem gerada (turno: ${turno}, ${emprestimos.hoje.length} emp. hoje [${empPend} pendente(s)], ${emprestimos.atrasados.length} emp. atrasado(s) no mês, ${alugueis.hoje.length} alug. hoje [${alugPend} pendente(s)], ${alugueis.atrasados.length} alug. atrasado(s) no mês, ${partes.length} parte(s)). Enviando para o Telegram...`);

  for (const parte of partes) {
    const response = await fetch(`https://api.telegram.org/bot${TELEGRAM_TOKEN}/sendMessage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: TELEGRAM_CHAT_ID,
        text: parte,
        parse_mode: 'HTML',
        link_preview_options: { is_disabled: true }
      })
    });
    const data = await response.json();
    if (!response.ok || !data.ok) {
      console.error('ERRO DO TELEGRAM:', data.description || response.statusText);
      process.exit(1);
    }
  }
  console.log('Mensagem enviada com sucesso ao Telegram!');
}

if (require.main === module) {
  run().catch(err => {
    console.error('Erro fatal do sistema:', err.message || err);
    process.exit(1);
  });
} else {
  module.exports = {
    hojeEmBahia,
    resolverTurno,
    normalizarTelefoneWA,
    linkWhatsApp,
    escHtml,
    splitIdent,
    mesLabel,
    tamanhoVisivel,
    contarEntidades,
    montarMensagemWhatsAppEmp,
    montarMensagemWhatsAppAlug,
    montarMensagem,
    dividirBlocos,
    textoMeses,
    inicioCobrancaEmp
  };
}
