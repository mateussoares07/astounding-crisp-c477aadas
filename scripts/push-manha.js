// Disparo matinal diário (09:00 BRT) de Notificação Push nativa no app
// com resumo consolidado de Boletos, Empréstimos e Aluguéis — exclusivo para João Paulo.
// Usa SUPA_URL e SUPA_KEY (sb_secret_*) do GitHub Secrets e lê chaves VAPID da RPC privada do Supabase.
// NUNCA imprime nomes de clientes, valores individuais ou e-mails nos logs públicos do GitHub Actions.

const webpush = require('web-push');

const SUPA_URL = (process.env.SUPA_URL || 'https://njxmkbottjywjggolott.supabase.co').trim().replace(/\/+$/, '');
const SUPA_KEY = (process.env.SUPA_KEY || '').trim();
const DESTINO_EMAIL = (process.env.PUSH_DESTINO_EMAIL || '').trim().toLowerCase();
const MODO_TESTE = String(process.env.PUSH_TESTE || '').trim().toLowerCase() === 'true';

const r2 = v => Math.round((Number(v) || 0) * 100) / 100;
const pad2 = n => String(n).padStart(2, '0');
const brl = v => 'R$ ' + Number(v || 0).toLocaleString('pt-BR', { minimumFractionDigits: 2, maximumFractionDigits: 2 });

function normTexto(s) {
  return String(s || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .trim();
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
  const dia = p('day'), mes = p('month'), ano = p('year');
  return {
    dia,
    mes,
    ano,
    iso: `${ano}-${pad2(mes)}-${pad2(dia)}`,
    comp: `${ano}-${pad2(mes)}`,
    br: `${pad2(dia)}/${pad2(mes)}`
  };
}

const ultimoDiaDoMes = (ano, mes) => new Date(Date.UTC(ano, mes, 0)).getUTCDate();
const vencimentoNoMes = (diaCobranca, ano, mes) => Math.min(Number(diaCobranca) || 1, ultimoDiaDoMes(ano, mes));

async function sb(path, { method = 'GET', body, prefer } = {}) {
  const headers = { apikey: SUPA_KEY };
  if (!SUPA_KEY.startsWith('sb_')) headers.Authorization = `Bearer ${SUPA_KEY}`;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (prefer) headers.Prefer = prefer;
  const res = await fetch(`${SUPA_URL}/rest/v1/${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  const txt = await res.text();
  if (!res.ok) {
    throw new Error(`Supabase ${method} ${path.split('?')[0]} -> HTTP ${res.status}`);
  }
  return txt ? JSON.parse(txt) : [];
}

async function sbTodas(tabela, filtro = '') {
  const out = [];
  for (let off = 0; ; off += 1000) {
    const page = await sb(`${tabela}?select=*${filtro}&order=id&limit=1000&offset=${off}`);
    out.push(...page);
    if (page.length < 1000) break;
  }
  return out;
}

function resumirBoletos(boletos, hoje) {
  const pend = boletos.filter(b => b.status !== 'PAGO');
  const hojeLista = pend.filter(b => String(b.vencimento || '').slice(0, 10) === hoje.iso);
  const atrasados = pend.filter(b => String(b.vencimento || '').slice(0, 10) < hoje.iso);
  return {
    hojeQtd: hojeLista.length,
    hojeVal: r2(hojeLista.reduce((s, b) => s + Number(b.valor || 0), 0)),
    atrasoQtd: atrasados.length,
    atrasoVal: r2(atrasados.reduce((s, b) => s + Number(b.valor || 0), 0))
  };
}

function resumirEmprestimos(emprestimos, meses, hoje) {
  const ativos = emprestimos.filter(e => !e.quitado && !e.congelado);
  const mesesPorEmp = new Map();
  for (const m of meses) {
    if (!mesesPorEmp.has(m.emprestimo_id)) mesesPorEmp.set(m.emprestimo_id, []);
    mesesPorEmp.get(m.emprestimo_id).push(m);
  }
  const venceHoje = dia => {
    const d = Number(dia) || 1;
    return d === hoje.dia || (hoje.dia === ultimoDiaDoMes(hoje.ano, hoje.mes) && d > hoje.dia);
  };

  let hojeQtd = 0, hojeVal = 0, atrasoQtd = 0, atrasoVal = 0;
  for (const e of ativos) {
    const doEmp = mesesPorEmp.get(e.id) || [];
    const emAberto = doEmp.filter(m => r2(Number(m.valor_devido) - Number(m.valor_pago)) > 0.004);
    const linhaHoje = doEmp.find(m => String(m.competencia || '').slice(0, 7) === hoje.comp);

    if (venceHoje(e.dia_cobranca)) {
      const restanteHoje = linhaHoje
        ? r2(Math.max(0, Number(linhaHoje.valor_devido) - Number(linhaHoje.valor_pago)))
        : r2(e.valor_cobranca);
      if (restanteHoje > 0.004) {
        hojeQtd++;
        hojeVal = r2(hojeVal + restanteHoje);
      }
    }

    const atrasadosEmp = emAberto.filter(m => {
      const comp = String(m.competencia || '').slice(0, 7);
      if (comp < hoje.comp) return true;
      if (comp === hoje.comp) return vencimentoNoMes(e.dia_cobranca, hoje.ano, hoje.mes) < hoje.dia;
      return false;
    });
    const somaAtrasoEmp = r2(atrasadosEmp.reduce((s, m) => s + (Number(m.valor_devido) - Number(m.valor_pago)), 0));
    if (somaAtrasoEmp > 0.004) {
      atrasoQtd++;
      atrasoVal = r2(atrasoVal + somaAtrasoEmp);
    }
  }
  return { hojeQtd, hojeVal, atrasoQtd, atrasoVal };
}

function resumirAlugueis(imoveis, alugPags, hoje) {
  const pagoNoMes = new Set(
    alugPags.filter(p => p.pago && String(p.mes || '').slice(0, 7) === hoje.comp).map(p => p.imovel_id)
  );
  const ativos = imoveis.filter(i => i.ativo !== false && String(i.inicio || '').slice(0, 7) <= hoje.comp);
  const venceHoje = dia => {
    const d = Number(dia) || 1;
    return d === hoje.dia || (hoje.dia === ultimoDiaDoMes(hoje.ano, hoje.mes) && d > hoje.dia);
  };

  let hojeQtd = 0, hojeVal = 0, atrasoQtd = 0, atrasoVal = 0;
  for (const i of ativos) {
    if (pagoNoMes.has(i.id)) continue;
    const val = r2(i.valor);
    if (venceHoje(i.dia)) {
      hojeQtd++;
      hojeVal = r2(hojeVal + val);
    } else if (vencimentoNoMes(i.dia, hoje.ano, hoje.mes) < hoje.dia) {
      atrasoQtd++;
      atrasoVal = r2(atrasoVal + val);
    }
  }
  return { hojeQtd, hojeVal, atrasoQtd, atrasoVal };
}

function montarNotificacaoManha(hoje, bol, emp, alug, teste = false) {
  const linhas = [];

  if (bol.hojeQtd > 0 || bol.atrasoQtd > 0) {
    const partes = [];
    if (bol.hojeQtd > 0) partes.push(`${bol.hojeQtd} hoje (${brl(bol.hojeVal)})`);
    if (bol.atrasoQtd > 0) partes.push(`${bol.atrasoQtd} atrasado${bol.atrasoQtd === 1 ? '' : 's'} (${brl(bol.atrasoVal)})`);
    linhas.push(`🧾 Boletos: ${partes.join(' · ')}`);
  }

  if (emp.hojeQtd > 0 || emp.atrasoQtd > 0) {
    const partes = [];
    if (emp.hojeQtd > 0) partes.push(`${emp.hojeQtd} hoje (${brl(emp.hojeVal)})`);
    if (emp.atrasoQtd > 0) partes.push(`${emp.atrasoQtd} em atraso (${brl(emp.atrasoVal)})`);
    linhas.push(`💰 Empréstimos: ${partes.join(' · ')}`);
  }

  if (alug.hojeQtd > 0 || alug.atrasoQtd > 0) {
    const partes = [];
    if (alug.hojeQtd > 0) partes.push(`${alug.hojeQtd} hoje (${brl(alug.hojeVal)})`);
    if (alug.atrasoQtd > 0) partes.push(`${alug.atrasoQtd} atrasado${alug.atrasoQtd === 1 ? '' : 's'} (${brl(alug.atrasoVal)})`);
    linhas.push(`🏠 Aluguéis: ${partes.join(' · ')}`);
  }

  if (!linhas.length && !teste) {
    return null;
  }

  const baseTitle = `☀️ Resumo do dia (${hoje.br})`;
  const title = teste ? `[Teste] ${baseTitle}` : baseTitle;
  const body = linhas.length
    ? linhas.join('\n')
    : 'Tudo em dia hoje! Nenhum boleto, empréstimo ou aluguel pendente para hoje.';
  return { title, body };
}

function filtrarAssinaturasChefe(subs) {
  return subs.filter(s => {
    if (!s || s.ativo === false || s.perfil !== 'admin') return false;
    if (DESTINO_EMAIL) return String(s.email || '').trim().toLowerCase() === DESTINO_EMAIL;
    const nome = normTexto(s.nome);
    return nome.includes('joao paulo');
  });
}

async function run() {
  if (!SUPA_KEY) {
    console.error('ERRO: SUPA_KEY não encontrada.');
    process.exit(1);
  }

  const hoje = hojeEmBahia();
  console.log(`Iniciando resumo matinal 09h (data Bahia: ${hoje.iso}, teste: ${MODO_TESTE})...`);

  const cfgRows = await sb('rpc/get_push_config', { method: 'POST', body: {} });
  const cfg = Array.isArray(cfgRows) ? cfgRows[0] : null;
  if (!cfg || !cfg.vapid_public_key || !cfg.vapid_private_key) {
    console.error('ERRO: Chaves VAPID não encontradas em get_push_config.');
    process.exit(1);
  }

  const [subsTodas, boletos, emprestimos, meses, imoveis, alugPags] = await Promise.all([
    sbTodas('push_subscriptions', '&ativo=eq.true&perfil=eq.admin'),
    sbTodas('boletos'),
    sbTodas('emprestimos'),
    sbTodas('emprestimo_meses'),
    sbTodas('imoveis'),
    sbTodas('alug_pags')
  ]);

  const subsAlvo = filtrarAssinaturasChefe(subsTodas);
  if (!subsAlvo.length) {
    console.log('Nenhum dispositivo push ativo encontrado para o destinatário (ative o sininho no app).');
    return;
  }

  const bol = resumirBoletos(boletos, hoje);
  const emp = resumirEmprestimos(emprestimos, meses, hoje);
  const alug = resumirAlugueis(imoveis, alugPags, hoje);

  console.log(
    `Contadores (sem PII): bol_hoje=${bol.hojeQtd} bol_atr=${bol.atrasoQtd} | emp_hoje=${emp.hojeQtd} emp_atr=${emp.atrasoQtd} | alug_hoje=${alug.hojeQtd} alug_atr=${alug.atrasoQtd} | disp=${subsAlvo.length}`
  );

  const notif = montarNotificacaoManha(hoje, bol, emp, alug, MODO_TESTE);
  if (!notif) {
    console.log('Nenhuma pendência ou vencimento hoje — nenhum push enviado.');
    return;
  }

  webpush.setVapidDetails(cfg.vapid_subject, cfg.vapid_public_key, cfg.vapid_private_key);

  const payload = JSON.stringify({
    title: notif.title,
    body: notif.body,
    url: './#home',
    tag: MODO_TESTE ? `gf-manha-teste-${Date.now()}` : `gf-manha-09h-${hoje.iso}`
  });

  let enviados = 0, expirados = 0, falhas = 0;
  for (const sub of subsAlvo) {
    try {
      await webpush.sendNotification(
        { endpoint: sub.endpoint, keys: { p256dh: sub.p256dh, auth: sub.auth } },
        payload,
        { TTL: 3600, urgency: 'high' }
      );
      enviados++;
    } catch (err) {
      const code = Number((err && err.statusCode) || 0);
      if (code === 404 || code === 410) {
        expirados++;
        await sb(`push_subscriptions?id=eq.${encodeURIComponent(sub.id)}`, {
          method: 'PATCH',
          prefer: 'return=minimal',
          body: { ativo: false, atualizado_em: new Date().toISOString() }
        }).catch(() => {});
      } else {
        falhas++;
        console.error(`Falha ao enviar web-push (HTTP ${code || 'erro'}).`);
      }
    }
  }
  console.log(`Push matinal concluído: enviados=${enviados} expirados=${expirados} falhas=${falhas}`);
}

if (require.main === module) {
  run().catch(err => {
    console.error('Erro fatal no push matinal:', err.message || err);
    process.exit(1);
  });
} else {
  module.exports = {
    hojeEmBahia,
    resumirBoletos,
    resumirEmprestimos,
    resumirAlugueis,
    montarNotificacaoManha,
    filtrarAssinaturasChefe
  };
}
