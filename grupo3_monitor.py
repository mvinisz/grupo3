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


def gerar_painel(itens_atuais, estado, erros):
    agora = time.time()
    itens = sorted(itens_atuais, key=lambda i: -estado.get(chave(i), {}).get("primeiro", agora))

    def idade(ts):
        m = int((agora - ts) / 60)
        return "agora" if m < 1 else (f"há {m} min" if m < 60 else f"há {m // 60}h{m % 60:02d}")

    cards = []
    for it in itens:
        e = estado.get(chave(it), {})
        janela_novo = 20 * 60 if NUVEM else INTERVALO_MINUTOS * 60 + 30
        novo = agora - e.get("primeiro", agora) < janela_novo
        img = (f'<img src="{html.escape(it["imagem"])}" loading="lazy" alt="">'
               if it.get("imagem") else '<div class="semimg">🛒</div>')
        orig = f'<s>{html.escape(it["preco_original"])}</s>' if it.get("preco_original") else ""
        cards.append(f"""
<a class="card{' novo' if novo else ''}" href="{html.escape(it['link'] or '#')}" target="_blank" rel="noopener">
  {img}
  <div class="info">
    <div class="topo"><span class="site">{html.escape(it['site'])}</span>
      <span class="idade" data-ts="{int(e.get('primeiro', agora))}" data-novo="{1 if novo else 0}">{'NOVO • ' if novo else ''}{idade(e.get('primeiro', agora))}</span></div>
    <div class="titulo">{html.escape(it['titulo'])}</div>
    <div class="preco">{html.escape(it['preco'])} {orig}</div>
    <div class="status">⏳ {html.escape(it['status'])}</div>
  </div>
</a>""")

    erros_html = "".join(f'<div class="erro">⚠️ {html.escape(n)}: {html.escape(m)}</div>' for n, m in erros)
    vazio = '<p class="vazio">Nenhum grupo com 1 vaga agora. A página atualiza sozinha.</p>'
    PAINEL.write_text(f"""<!doctype html><html lang="pt-br"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>({len(itens)}) Falta 1 — Grupos de 3</title>
<style>
 body{{margin:0;font-family:system-ui,Segoe UI,Roboto,sans-serif;background:#111;color:#eee}}
 header{{padding:16px 20px;background:#1b1b1b;border-bottom:3px solid #ff6a00;position:sticky;top:0}}
 h1{{margin:0;font-size:20px}} h1 b{{color:#ff6a00}} small{{color:#999}}
 .grade{{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:12px;padding:16px}}
 .card{{display:flex;gap:10px;background:#1c1c1c;border:1px solid #2a2a2a;border-radius:10px;
       padding:10px;color:inherit;text-decoration:none}}
 .card:hover{{border-color:#ff6a00}} .card.novo{{border-color:#2ecc71;box-shadow:0 0 0 1px #2ecc71}}
 .card img,.semimg{{width:86px;height:86px;object-fit:cover;border-radius:8px;background:#fff;flex:none;
       display:flex;align-items:center;justify-content:center;font-size:30px}}
 .info{{min-width:0;flex:1}} .topo{{display:flex;justify-content:space-between;font-size:11px;color:#999}}
 .site{{color:#ff6a00;font-weight:600}} .titulo{{font-size:14px;margin:4px 0;display:-webkit-box;
       -webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}}
 .preco{{font-weight:700;font-size:16px}} .preco s{{color:#777;font-weight:400;font-size:12px}}
 .status{{font-size:12px;color:#2ecc71;margin-top:2px}}
 .erro{{margin:8px 16px;color:#f39c12;font-size:13px}} .vazio{{padding:30px;color:#999}}
</style></head><body>
<header><h1><b>{len(itens)}</b> grupos com falta de 1 pessoa</h1>
<small>Última varredura: {agora_br():%d/%m %H:%M} <span id="ha" data-ts="{int(agora)}"></span> •
{'atualiza sozinho a cada ~10-15 min' if NUVEM else f'próxima em ~{INTERVALO_MINUTOS} min'} •
vaga única fecha rápido: se o link abrir "criar grupo", alguém já completou</small></header>
{erros_html}
<div class="grade">{''.join(cards) or vazio}</div>
<script>
function tempo(ts){{const m=Math.floor((Date.now()/1000-ts)/60);
  return m<1?'agora':(m<60?'há '+m+' min':'há '+Math.floor(m/60)+'h'+String(m%60).padStart(2,'0'));}}
function atualiza(){{
  const ha=document.getElementById('ha'); if(ha) ha.textContent='('+tempo(+ha.dataset.ts)+')';
  document.querySelectorAll('.idade').forEach(e=>{{
    e.textContent=(e.dataset.novo==='1'?'NOVO • ':'')+'listado '+tempo(+e.dataset.ts);}});
}}
atualiza(); setInterval(atualiza,30000);
</script>
</body></html>""", encoding="utf-8")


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
        if self.path.split("?")[0] not in ("/", "/painel.html"):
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
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log("=" * 56)
    log(f"NO CELULAR (mesmo Wi-Fi), abra:  http://{ip_local()}:{PORTA}")
    log("=" * 56)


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

        if PAINEL_NO_CELULAR and not args.uma_vez:
            iniciar_servidor()

        estado = carregar_estado()
        primeira = True
        while True:
            log("Varrendo sites...")
            ciclo(contexto, estado)
            if primeira and not NUVEM:
                webbrowser.open(PAINEL.as_uri())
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
