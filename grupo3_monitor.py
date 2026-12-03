# -*- coding: utf-8 -*-
"""
Monitor de "Grupo de 3" do AliExpress
-------------------------------------
Varre sites que divulgam links de compra em grupo e mostra SÓ os grupos
em que falta 1 pessoa. Gera um painel (painel.html) que se atualiza sozinho
e, se você quiser, manda aviso no Telegram.

Uso:
    python grupo3_monitor.py              -> roda em loop (padrão: a cada 5 min)
    python grupo3_monitor.py --uma-vez    -> faz uma varredura e sai
    python grupo3_monitor.py --login      -> abre o navegador para você fazer
                                             login nos sites que exigem (1x só)
    python grupo3_monitor.py --ver        -> roda mostrando o navegador (debug)
"""

import argparse
import html
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# =====================================================================
# CONFIGURAÇÃO — edite aqui
# =====================================================================

# Sites monitorados. Para adicionar outro, copie uma linha e troque nome/url.
#   login=True  -> o site exige conta (rode uma vez com --login)
#   ativo=False -> ignora o site
SITES = [
    {"nome": "Nerd Ofertas",   "url": "https://nerdofertas.com/compraemgrupo/", "ativo": True},
    {"nome": "Achou.pro",      "url": "https://achou.pro/grupos/",               "ativo": True},
    {"nome": "GroupBuyFinder", "url": "https://app.groupbuyfinder.com/home",     "ativo": True, "tipo": "groupbuyfinder"},
    # Tópico do Pelando: comentários com "falta 1" + link. Costuma ter muito
    # comentário antigo (grupo já fechado), por isso vem desligado.
    {"nome": "Pelando (tópico)", "url": "https://www.pelando.com.br/t/grupo-3-aliexpress-4726", "ativo": False},
]

INTERVALO_MINUTOS = 5          # de quanto em quanto tempo varrer
PAINEL_NO_CELULAR = True       # abre o painel no celular pelo Wi-Fi de casa
PORTA = 8765
ROLAGENS_POR_PAGINA = 8        # quantas vezes rolar a página p/ carregar mais itens

# Filtros opcionais
PRECO_MAXIMO = None            # ex.: 20.0  -> só mostra grupos até R$ 20
PALAVRAS_CHAVE = []            # ex.: ["fone", "carregador"] -> só esses produtos
PALAVRAS_BLOQUEADAS = []       # ex.: ["anime", "boneca"]   -> esconde esses

# Telegram (opcional). Crie um bot com o @BotFather, pegue o token, mande
# uma mensagem pro bot e descubra seu chat_id em
# https://api.telegram.org/bot<TOKEN>/getUpdates
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")      # ou cole o token entre as aspas
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")  # ou cole o chat_id entre as aspas

# =====================================================================
# Daqui pra baixo não precisa mexer
# =====================================================================

PASTA = Path(__file__).resolve().parent
PAINEL = PASTA / "painel.html"
ESTADO = PASTA / "estado.json"
PERFIL = PASTA / "perfil_navegador"   # guarda cookies/login entre execuções
BRASILIA = timezone(timedelta(hours=-3))
NUVEM = False                          # ligado com --nuvem (GitHub)


def agora_br():
    return datetime.now(BRASILIA)

# Frases que indicam "falta 1 pessoa" nos diferentes sites
PADRAO_FALTA_1 = (
    r"falta(?:m)?\s+(?:s[oó]\s+)?(?:mais\s+)?(?:apenas\s+)?(?:1|um|uma)(?!\s*\d)\b"
    r"|[uú]ltima\s+vaga"
    r"|mais\s+(?:1|um|uma)\s+para"
    r"|(?:^|\s)(?:1|uma)\s+vaga\b"
    r"|uma\s+pessoa\s+faltando"
    r"|\b2\s*/\s*3\b"
)

# JavaScript que roda dentro da página: acha os textos de "falta 1",
# sobe até o "card" do produto e extrai nome, preço, link e imagem.
JS_EXTRAIR = r"""
(padrao) => {
  const re = new RegExp(padrao, 'i');
  const limpa = s => (s || '').replace(/\s+/g, ' ').trim();
  const rePreco = /R\$\s?\d{1,3}(?:\.\d{3})*,\d{2}/;
  const reAliLink = /https?:\/\/(?:[a-z]+\.)?aliexpress\.[a-z.]+\/[^\s"'<>]+|a\.aliexpress\.com\/_[A-Za-z0-9]+/i;

  // 1) elementos mais "fundos" cujo texto bate com o padrão
  const todos = Array.from(document.body.querySelectorAll('*'))
    .filter(el => !['SCRIPT','STYLE','NOSCRIPT','TEMPLATE'].includes(el.tagName));
  const bate = new Set(todos.filter(el => {
    const t = limpa(el.textContent);
    return t.length > 0 && t.length < 220 && re.test(t);
  }));
  const folhas = [...bate].filter(el => ![...el.children].some(c => bate.has(c)));

  const ehCard = el => {
    const t = el.textContent || '';
    const temLink = el.closest('a[href]') || el.querySelector('a[href]') || reAliLink.test(t)
                    || el.matches('[data-offer-id],article');
    const temTitulo = el.querySelector('h1,h2,h3,h4,h5');
    return (temLink || temTitulo) && (rePreco.test(t) || reAliLink.test(t));
  };

  const saida = [];
  const vistos = new Set();
  for (const folha of folhas) {
    let card = folha, passos = 0;
    while (card.parentElement && !ehCard(card) && passos < 14) {
      card = card.parentElement; passos++;
    }
    if (!ehCard(card)) continue;
    const textoCard = limpa(card.textContent);
    if (textoCard.length > 2500) continue;          // subiu demais (pegou a página toda)
    if (vistos.has(card)) continue;
    vistos.add(card);

    // link: preferir link direto do AliExpress, senão o link do card
    let link = '';
    const anchors = [card.closest('a[href]'), ...card.querySelectorAll('a[href]')].filter(Boolean);
    const ali = anchors.find(a => /aliexpress/i.test(a.href));
    const bom = anchors.find(a => a.href && !/^javascript:/i.test(a.href) &&
                                   a.getAttribute('href') !== '#');
    link = (ali || bom || {}).href || '';
    if (!link) {
      const m = textoCard.match(reAliLink);
      if (m) link = m[0].startsWith('http') ? m[0] : 'https://' + m[0];
    }
    // Achou.pro: card sem <a>, o grupo abre pelo código da oferta
    const oferta = card.closest('[data-offer-id]') || card.querySelector('[data-offer-id]');
    if (oferta && (!link || /^javascript:|#$/.test(link)) && /achou\.pro/.test(location.host)) {
      link = 'https://achou.pro/grupode3aliexpress/#o/' + oferta.getAttribute('data-offer-id');
    }
    if (!link) link = location.href.split('#')[0] + '#' + encodeURIComponent(textoCard.slice(0, 60));

    // título
    let titulo = '';
    const h = card.querySelector('h1,h2,h3,h4,h5,[class*="title" i],[class*="titulo" i],[class*="name" i],[class*="nome" i]');
    if (h) titulo = limpa(h.textContent);
    const img = card.querySelector('img');
    if (!titulo && img && img.alt) titulo = limpa(img.alt);
    if (!titulo) {
      titulo = (card.innerText || '').split('\n').map(limpa)
        .filter(s => s && !rePreco.test(s) && !re.test(s))
        .sort((a, b) => b.length - a.length)[0] || textoCard.slice(0, 140);
    }

    if (reAliLink.test(titulo)) titulo = limpa(folha.textContent);   // comentários (Pelando)

    const precos = textoCard.match(new RegExp(rePreco.source, 'g')) || [];
    saida.push({
      titulo: titulo.slice(0, 200),
      preco: precos[0] || '',
      preco_original: precos[1] || '',
      status: limpa(folha.textContent).slice(0, 120),
      link,
      oferta_id: oferta ? oferta.getAttribute('data-offer-id') : '',
      imagem: img ? (img.currentSrc || img.src || '') : '',
    });
  }
  return saida;
}
"""

JS_CARREGAR_MAIS = r"""
() => {
  const re = /carregar mais|ver mais|mostrar mais|load more|mais grupos/i;
  const b = Array.from(document.querySelectorAll('button, a'))
    .find(e => re.test(e.textContent || '') && e.offsetParent !== null);
  if (b) { b.click(); return true; }
  return false;
}
"""


def log(msg):
    print(f"[{agora_br():%H:%M:%S}] {msg}", flush=True)


def preco_float(txt):
    m = re.search(r"([\d.]+,\d{2})", txt or "")
    return float(m.group(1).replace(".", "").replace(",", ".")) if m else None


def passa_filtros(item):
    t = item["titulo"].lower()
    if PALAVRAS_CHAVE and not any(p.lower() in t for p in PALAVRAS_CHAVE):
        return False
    if any(p.lower() in t for p in PALAVRAS_BLOQUEADAS):
        return False
    if PRECO_MAXIMO is not None:
        p = preco_float(item["preco"])
        if p is not None and p > PRECO_MAXIMO:
            return False
    return True


def link_direto(item, convites):
    """Troca o link da página do site pelo link que entra direto no grupo."""
    link = item.get("link", "")
    # Nerd Ofertas: botão "Entrar no grupo" da página do produto
    m = re.search(r"nerdofertas\.com/compraemgrupo/p/(\d+)", link)
    if m:
        return f"https://nerdofertas.com/compraemgrupo/api/go/{m.group(1)}?from=0"
    # Achou.pro: link de convite que veio junto com a lista de grupos
    oid = item.get("oferta_id")
    if oid and convites.get(oid):
        return convites[oid]
    return link


def varrer_site(contexto, site):
    pagina = contexto.new_page()
    convites = {}   # id da oferta -> link de convite do grupo (Achou.pro)

    def guardar_convites(resp):
        try:
            if "json" not in resp.headers.get("content-type", ""):
                return
            dados = resp.json()
        except Exception:
            return
        if isinstance(dados, dict) and isinstance(dados.get("offers"), list):
            for o in dados["offers"]:
                if isinstance(o, dict) and o.get("public_id") and o.get("affiliate_url"):
                    convites[o["public_id"]] = o["affiliate_url"]

    pagina.on("response", guardar_convites)
    try:
        pagina.goto(site["url"], wait_until="domcontentloaded", timeout=45000)
        try:
            pagina.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        pagina.wait_for_timeout(2500)
        for _ in range(ROLAGENS_POR_PAGINA):
            pagina.mouse.wheel(0, 4000)
            pagina.wait_for_timeout(1200)
            try:
                if pagina.evaluate(JS_CARREGAR_MAIS):
                    pagina.wait_for_timeout(2000)
            except Exception:
                pass
        itens = pagina.evaluate(JS_EXTRAIR, PADRAO_FALTA_1)
        for i in itens:
            i["site"] = site["nome"]
            i["link"] = link_direto(i, convites)
        return itens
    finally:
        pagina.close()


# ---------------------------------------------------------------------
# GroupBuyFinder: app em Flutter (desenha a tela como imagem). A lista
# vem com quantas pessoas já entraram; o link do grupo só aparece quando
# se toca no card, então o programa toca nos grupos com 1 vaga, um por um.
# ---------------------------------------------------------------------
GBF_SEGUNDOS = 100          # tempo máximo por varredura abrindo cards

JS_GBF_CARDS = """() => [...document.querySelectorAll('flt-semantics[role=group]')].map(e => {
  const r = e.getBoundingClientRect();
  return {t: (e.innerText || e.getAttribute('aria-label') || '').replace(/\\s+/g, ' '),
          x: r.x + r.width / 2, y: r.y + 40, w: r.width, h: r.height};
}).filter(c => c.w > 150 && c.w < 200 && c.h > 150 && c.y > 80 && c.y < 820)"""


def _brl(v):
    try:
        return "R$ " + f"{float(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return ""


def varrer_groupbuyfinder(contexto, site, cache):
    pagina = contexto.new_page()
    pagina.set_viewport_size({"width": 400, "height": 850})
    lista, detalhes = {}, {}

    def ouvir(resp):
        if "api.groupbuyfinder.com" not in resp.url:
            return
        try:
            dados = resp.json()
        except Exception:
            return
        if "/api/v2/offers?" in resp.url and isinstance(dados, dict):
            for o in dados.get("items", []) or []:
                if isinstance(o, dict) and "id" in o:
                    lista[o["id"]] = o
        m = re.search(r"/api/v2/offers/(\d+)$", resp.url)
        if m and isinstance(dados, dict):
            detalhes[int(m.group(1))] = dados

    pagina.on("response", ouvir)
    try:
        pagina.goto(site["url"], wait_until="domcontentloaded", timeout=45000)
        pagina.wait_for_timeout(8000)
        ph = pagina.locator("flt-semantics-placeholder")      # liga a leitura de tela
        if ph.count():
            try:
                ph.first.dispatch_event("click")
            except Exception:
                ph.first.focus()
                pagina.keyboard.press("Enter")
            pagina.wait_for_timeout(2500)
        for txt in ["Recusar", "Pular"]:                        # cookies e apresentação
            loc = pagina.get_by_text(txt, exact=True)
            if loc.count():
                loc.first.click(force=True)
                pagina.wait_for_timeout(3000)
        vagas = pagina.get_by_text("Vagas", exact=True)          # ordena: quase cheios primeiro
        if vagas.count():
            vagas.first.click(force=True)
            pagina.wait_for_timeout(5000)

        agora_utc = datetime.now(timezone.utc)

        def aberto_1vaga(o):
            if (o.get("targetGroupSize") or 3) - (o.get("currentGroupSize") or 0) != 1:
                return False
            try:
                exp = datetime.fromisoformat(str(o.get("expiresAt")).replace("Z", "+00:00"))
                return exp > agora_utc
            except Exception:
                return True

        inicio = time.time()
        vistos = set()
        sem_novidade = 0
        while time.time() - inicio < GBF_SEGUNDOS and sem_novidade < 6:
            clicou = False
            for c in pagina.evaluate(JS_GBF_CARDS):
                o = next((o for o in lista.values()
                          if o["id"] not in vistos and o.get("title", "")[:30] and o["title"][:30] in c["t"]), None)
                if not o:
                    continue
                vistos.add(o["id"])
                if not aberto_1vaga(o) or str(o["id"]) in cache:
                    continue
                pagina.mouse.click(c["x"], c["y"])
                for _ in range(20):
                    if o["id"] in detalhes:
                        break
                    pagina.wait_for_timeout(250)
                link = (detalhes.get(o["id"]) or {}).get("link")
                if link:
                    cache[str(o["id"])] = link
                pagina.go_back()
                pagina.wait_for_timeout(1200)
                if not pagina.evaluate(JS_GBF_CARDS):
                    pagina.keyboard.press("Escape")
                    pagina.wait_for_timeout(1200)
                clicou = True
                break
            if not clicou:
                antes = len(vistos)
                pagina.mouse.move(200, 600)
                pagina.mouse.wheel(0, 600)
                pagina.wait_for_timeout(1200)
                sem_novidade = sem_novidade + 1 if len(vistos) == antes else 0

        itens = []
        for o in lista.values():
            link = cache.get(str(o["id"]))
            if not aberto_1vaga(o) or not link:
                continue
            itens.append({
                "titulo": (o.get("title") or "")[:200],
                "preco": _brl(o.get("price")),
                "preco_original": _brl(o.get("originalPrice")) if o.get("originalPrice") else "",
                "status": f"Falta 1 pessoa ({o.get('currentGroupSize')}/{o.get('targetGroupSize')})",
                "link": link,
                "imagem": o.get("imageUrl") or "",
                "site": site["nome"],
            })
        # não deixa o cache crescer para sempre
        if len(cache) > 3000:
            for k in list(cache)[:-2000]:
                del cache[k]
        return itens
    finally:
        pagina.close()


def carregar_estado():
    try:
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    except Exception:
        return {}


def salvar_estado(estado):
    ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")


def chave(item):
    return item["link"] or f'{item["site"]}|{item["titulo"]}'


def avisar_telegram(novos):
    if not (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID) or not novos:
        return
    for it in novos[:15]:
        texto = (f"🟢 Falta 1 pessoa!\n{it['titulo']}\n{it['preco']}  •  {it['site']}\n{it['link']}")
        dados = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": texto}).encode()
        try:
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage", dados, timeout=15)
        except Exception as e:
            log(f"Telegram falhou: {e}")


ICONE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
<rect width="512" height="512" rx="110" fill="#141414"/>
<circle cx="176" cy="200" r="58" fill="#ff6a00"/><circle cx="336" cy="200" r="58" fill="#ff6a00"/>
<circle cx="256" cy="330" r="58" fill="none" stroke="#2ecc71" stroke-width="22" stroke-dasharray="26 18"/>
<text x="256" y="350" font-family="Arial,sans-serif" font-size="70" font-weight="700" fill="#2ecc71" text-anchor="middle">+1</text>
</svg>"""

MANIFEST = {
    "name": "Grupo de 3 — Falta 1",
    "short_name": "Grupo de 3",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    "background_color": "#0f0f10",
    "theme_color": "#141414",
    "icons": [{"src": "icone.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
}

# Service worker: sempre busca a versão nova; usa a cópia guardada só sem internet
SW_JS = """const C='g3-v1';
self.addEventListener('install',e=>self.skipWaiting());
self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));
self.addEventListener('fetch',e=>{
  const u=new URL(e.request.url);
  if(e.request.method!=='GET'||u.origin!==location.origin) return;
  e.respondWith(fetch(e.request).then(r=>{const c=r.clone();caches.open(C).then(x=>x.put(e.request.url.split('?')[0],c));return r;})
    .catch(()=>caches.match(e.request.url.split('?')[0])));
});"""

ARQUIVOS_APP = ("dados.json", "manifest.json", "sw.js", "icone.svg")


def gerar_painel(itens_atuais, estado, erros):
    agora = time.time()
    itens = []
    for it in sorted(itens_atuais, key=lambda i: -estado.get(chave(i), {}).get("primeiro", agora)):
        itens.append({
            "titulo": it.get("titulo", ""), "preco": it.get("preco", ""),
            "preco_original": it.get("preco_original", ""), "status": it.get("status", ""),
            "link": it.get("link", ""), "imagem": it.get("imagem", ""), "site": it.get("site", ""),
            "primeiro": int(estado.get(chave(it), {}).get("primeiro", agora)),
        })
    dados = {"atualizado": int(agora), "itens": itens, "erros": [list(e) for e in erros]}
    texto = json.dumps(dados, ensure_ascii=False)

    pasta = PAINEL.parent
    (pasta / "dados.json").write_text(texto, encoding="utf-8")
    (pasta / "manifest.json").write_text(json.dumps(MANIFEST, ensure_ascii=False, indent=1), encoding="utf-8")
    (pasta / "sw.js").write_text(SW_JS, encoding="utf-8")
    (pasta / "icone.svg").write_text(ICONE_SVG, encoding="utf-8")

    try:
        modelo = (PASTA / "app.html").read_text(encoding="utf-8")
    except FileNotFoundError:
        log("Falta o arquivo app.html na pasta do programa.")
        modelo = "<meta charset=utf-8><p>Falta o arquivo app.html.</p><script>const DADOS_INICIAIS=/*__DADOS__*/null;</script>"
    # embute os dados na página (abre mesmo sem internet / direto do arquivo)
    PAINEL.write_text(modelo.replace("/*__DADOS__*/null", texto.replace("</", "<\\/")), encoding="utf-8")


def ciclo(contexto, estado):
    todos, erros = [], []
    for site in [s for s in SITES if s.get("ativo", True)]:
        try:
            if site.get("tipo") == "groupbuyfinder":
                itens = varrer_groupbuyfinder(contexto, site, estado.setdefault("_links", {}))
            else:
                itens = varrer_site(contexto, site)
            log(f"{site['nome']}: {len(itens)} com falta de 1")
            todos.extend(itens)
        except Exception as e:
            erros.append((site["nome"], str(e).splitlines()[0][:150]))
            log(f"{site['nome']}: ERRO {e}")

    # remove duplicados e aplica filtros
    unicos = {}
    for it in todos:
        if passa_filtros(it):
            unicos.setdefault(chave(it), it)
    atuais = list(unicos.values())

    agora = time.time()
    novos = []
    for it in atuais:
        k = chave(it)
        if k not in estado:
            estado[k] = {"primeiro": agora}
            novos.append(it)
        estado[k]["ultimo"] = agora
    # esquece o que sumiu há mais de 1 dia
    for k in [k for k, v in estado.items()
              if not k.startswith("_") and agora - v.get("ultimo", 0) > 86400]:
        del estado[k]

    salvar_estado(estado)
    gerar_painel(atuais, estado, erros)
    avisar_telegram(novos)
    log(f"Total: {len(atuais)} grupos ({len(novos)} novos). Painel: {PAINEL}")


class _Painel(BaseHTTPRequestHandler):
    # Serve SÓ o painel (nunca a pasta, que tem os cookies do navegador)
    def do_GET(self):
        caminho = self.path.split("?")[0].lstrip("/")
        tipos = {"dados.json": "application/json", "manifest.json": "application/manifest+json",
                 "sw.js": "text/javascript", "icone.svg": "image/svg+xml"}
        if caminho in tipos:
            try:
                corpo = (PAINEL.parent / caminho).read_bytes()
            except FileNotFoundError:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", tipos[caminho] + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corpo)
            return
        if caminho not in ("", "painel.html", "index.html"):
            self.send_error(404)
            return
        try:
            dados = PAINEL.read_bytes()
        except FileNotFoundError:
            dados = ("<meta http-equiv='refresh' content='15'><body style='font:18px sans-serif'>"
                     "Primeira varredura em andamento... aguarde.</body>").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(dados)

    def log_message(self, *a):
        pass


def ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def iniciar_servidor():
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORTA), _Painel)
    except OSError as e:
        log(f"Painel no celular indisponível (porta {PORTA}): {e}")
        return False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log("=" * 56)
    log(f"NO CELULAR (mesmo Wi-Fi), abra:  http://{ip_local()}:{PORTA}")
    log("=" * 56)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--uma-vez", action="store_true")
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--ver", action="store_true", help="mostra o navegador")
    ap.add_argument("--nuvem", action="store_true", help="modo GitHub: 1 varredura, gera docs/index.html")
    args = ap.parse_args()

    if args.nuvem:
        global NUVEM, PAINEL, SITES
        NUVEM = True
        args.uma_vez = True
        PAINEL = PASTA / "docs" / "index.html"
        PAINEL.parent.mkdir(exist_ok=True)
        (PAINEL.parent / ".nojekyll").touch()
        SITES = [s for s in SITES if not s.get("login")]   # sem login na nuvem

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Falta instalar o Playwright. Rode:\n  pip install playwright\n  python -m playwright install chromium")
        sys.exit(1)

    with sync_playwright() as p:
        contexto = p.chromium.launch_persistent_context(
            str(PERFIL),
            headless=not (args.ver or args.login),
            locale="pt-BR",
            viewport={"width": 1280, "height": 900},
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
        )

        if args.login:
            for s in [s for s in SITES if s.get("login")]:
                contexto.new_page().goto(s["url"])
            input("\nFaça login nas abas abertas e depois aperte ENTER aqui...")
            contexto.close()
            print("Login salvo. Agora rode normalmente.")
            return

        servidor_ok = False
        if PAINEL_NO_CELULAR and not args.uma_vez:
            servidor_ok = iniciar_servidor()

        estado = carregar_estado()
        primeira = True
        while True:
            log("Varrendo sites...")
            ciclo(contexto, estado)
            if primeira and not NUVEM:
                # pelo servidor local o botão Atualizar funciona; direto do arquivo, não
                webbrowser.open(f"http://127.0.0.1:{PORTA}/" if servidor_ok else PAINEL.as_uri())
                primeira = False
            if args.uma_vez:
                break
            time.sleep(INTERVALO_MINUTOS * 60)
        contexto.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nParado.")
