// Utilitário local para enviar PDF/imagem de boleto ao bucket privado "boletos-arquivos"
// no Supabase Storage e vincular o anexo ao registro da tabela public.boletos.
// Uso:
//   node scripts/subir-boleto-storage.js <boleto_id> <caminho_arquivo_local> [storage_path]
// Credenciais lidas de variáveis de ambiente ou arquivo local ".env.boletos" (ignorado pelo Git):
//   SUPA_URL (opcional, usa o projeto padrão)
//   SUPA_PUBLISHABLE_KEY (opcional, usa a chave pública do app)
//   SUPA_SECRET_KEY (opcional: chave sb_secret_... para bypass RLS)
//   ou SUPA_EMAIL + SUPA_PASSWORD (autenticação de usuário autorizado via GoTrue)

const fs = require('fs');
const path = require('path');

const DEFAULT_SUPA_URL = 'https://njxmkbottjywjggolott.supabase.co';
const DEFAULT_PUB_KEY = 'sb_publishable_XBz3VVHcPYa9i36veI3z4A_VtBJGHx1';
const BUCKET = 'boletos-arquivos';

const MIME_BY_EXT = {
  '.pdf': 'application/pdf',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.png': 'image/png',
  '.webp': 'image/webp'
};

function carregarEnvLocal() {
  const envPath = path.join(process.cwd(), '.env.boletos');
  if (!fs.existsSync(envPath)) return;
  const linhas = fs.readFileSync(envPath, 'utf8').split(/\r?\n/);
  for (const linha of linhas) {
    const l = linha.trim();
    if (!l || l.startsWith('#')) continue;
    const eq = l.indexOf('=');
    if (eq <= 0) continue;
    const k = l.slice(0, eq).trim();
    let v = l.slice(eq + 1).trim();
    if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) {
      v = v.slice(1, -1);
    }
    if (!process.env[k]) process.env[k] = v;
  }
}

function sanitizarNome(nome) {
  return String(nome || 'boleto')
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
    .replace(/[^a-zA-Z0-9._-]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 120) || 'boleto';
}

async function obterCredenciais(supaUrl, pubKey) {
  const secretKey = (process.env.SUPA_SECRET_KEY || process.env.SUPA_KEY || '').trim();
  if (secretKey) {
    const headers = { apikey: secretKey };
    if (!secretKey.startsWith('sb_')) headers.Authorization = `Bearer ${secretKey}`;
    return headers;
  }
  const email = (process.env.SUPA_EMAIL || '').trim();
  const password = (process.env.SUPA_PASSWORD || '').trim();
  if (!email || !password) {
    throw new Error('Configure SUPA_SECRET_KEY ou SUPA_EMAIL + SUPA_PASSWORD no ambiente ou em .env.boletos.');
  }
  const res = await fetch(`${supaUrl}/auth/v1/token?grant_type=password`, {
    method: 'POST',
    headers: { apikey: pubKey, 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password })
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.access_token) {
    throw new Error(`Falha ao autenticar no Supabase (${res.status}).`);
  }
  return { apikey: pubKey, Authorization: `Bearer ${data.access_token}` };
}

async function run() {
  carregarEnvLocal();
  const [boletoId, arquivoLocal, storagePathArg] = process.argv.slice(2);
  if (!boletoId || !arquivoLocal) {
    console.error('Uso: node scripts/subir-boleto-storage.js <boleto_id> <caminho_arquivo_local> [storage_path]');
    process.exit(1);
  }
  if (!fs.existsSync(arquivoLocal)) {
    console.error('Arquivo local não encontrado.');
    process.exit(1);
  }

  const ext = path.extname(arquivoLocal).toLowerCase();
  const mime = MIME_BY_EXT[ext];
  if (!mime) {
    console.error(`Formato não suportado (${ext}). Use PDF, JPG, PNG ou WEBP.`);
    process.exit(1);
  }

  const supaUrl = (process.env.SUPA_URL || DEFAULT_SUPA_URL).trim();
  const pubKey = (process.env.SUPA_PUBLISHABLE_KEY || DEFAULT_PUB_KEY).trim();
  const authHeaders = await obterCredenciais(supaUrl, pubKey);

  const nomeOriginal = path.basename(arquivoLocal);
  const nomeSeguro = sanitizarNome(nomeOriginal);
  const ym = new Date().toISOString().slice(0, 7);
  const storagePath = storagePathArg || `${ym}/${boletoId}-${nomeSeguro}`;
  const encodedPath = storagePath.split('/').map(encodeURIComponent).join('/');
  const bytes = fs.readFileSync(arquivoLocal);

  const upRes = await fetch(`${supaUrl}/storage/v1/object/${BUCKET}/${encodedPath}`, {
    method: 'POST',
    headers: {
      ...authHeaders,
      'Content-Type': mime,
      'x-upsert': 'true'
    },
    body: bytes
  });
  if (!upRes.ok) {
    const err = await upRes.text().catch(() => '');
    throw new Error(`Falha no upload para Storage (${upRes.status}): ${err.slice(0, 200)}`);
  }

  const patchRes = await fetch(`${supaUrl}/rest/v1/boletos?id=eq.${encodeURIComponent(boletoId)}`, {
    method: 'PATCH',
    headers: {
      ...authHeaders,
      'Content-Type': 'application/json',
      Prefer: 'return=minimal'
    },
    body: JSON.stringify({
      arquivo_path: storagePath,
      arquivo_nome: nomeOriginal,
      arquivo_mime: mime
    })
  });
  if (!patchRes.ok) {
    const err = await patchRes.text().catch(() => '');
    throw new Error(`Arquivo enviado, mas falhou ao vincular na tabela boletos (${patchRes.status}): ${err.slice(0, 200)}`);
  }

  console.log(JSON.stringify({ ok: true, boletoId, arquivo_path: storagePath, arquivo_mime: mime }));
}

run().catch(err => {
  console.error('Erro:', err.message || err);
  process.exit(1);
});
