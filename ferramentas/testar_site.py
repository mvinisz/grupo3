"""Abre um site no navegador automático e mostra o que aparece (para avaliar novas fontes)."""
import re, sys
from playwright.sync_api import sync_playwright
url = sys.argv[1]
with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(locale="pt-BR", user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36")
    r = pg.goto(url, wait_until="domcontentloaded", timeout=45000)
    pg.wait_for_timeout(8000)
    for _ in range(4):
        pg.mouse.wheel(0, 4000); pg.wait_for_timeout(1500)
    t = pg.inner_text("body")
    print("STATUS", r.status if r else None, "| URL", pg.url, "| chars", len(t))
    for frase in ["1 vaga", "falta 1", "Falta 1", "última vaga", "Última vaga", "faltam", "aliexpress.com", "Just a moment", "captcha"]:
        print(f"  {frase!r}: {t.count(frase)}")
    for m in re.finditer(r"[^\n]{0,80}(?:1 vaga|[Ff]alta 1|[Úú]ltima vaga)[^\n]{0,80}", t):
        print("  >>", m.group(0)[:170])
    print("--- inicio ---"); print(t[:1500])
    b.close()
