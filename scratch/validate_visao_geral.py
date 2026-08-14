import asyncio
import os
import subprocess
from pathlib import Path
from playwright.async_api import async_playwright

ROOT = Path('/root/wins_hub_unificado')
SCREENSHOTS_DIR = ROOT / 'scratch' / 'validation_screenshots'
SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

USER_INIT_SCRIPT = """
localStorage.setItem('wins_user', JSON.stringify({
  id: 'usr-admin-test',
  name: 'Rodrigo Almeida (SRE)',
  email: 'rodrigo.almeida@winshub.com.br',
  role: 'admin',
  roles: ['admin', 'maintenance_admin'],
  permissions: ['engenharia', 'agro', 'logistica', 'saude', 'empresa360', 'comercial', 'relatorios']
}));
"""

async def run_validation():
    print("=== TESTANDO VISÃO GERAL E DEMAIS VERTICAIS ===")
    
    server = subprocess.Popen(
        ['npx', 'vite', 'preview', '--host', '127.0.0.1', '--port', '4173'],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE
    )
    await asyncio.sleep(2)

    target = 'http://127.0.0.1:4173'
    
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True, args=['--no-sandbox', '--disable-setuid-sandbox'])
            ctx = await browser.new_context(viewport={'width': 1920, 'height': 1080})
            await ctx.add_init_script(USER_INIT_SCRIPT)
            page = await ctx.new_page()

            console_msgs = []
            page_errors = []
            page.on('console', lambda msg: console_msgs.append(f"[{msg.type}] {msg.text}"))
            page.on('pageerror', lambda err: page_errors.append(str(err)))

            # 1. Carrega /visao-geral
            print("\n1. Navegando para /visao-geral...")
            resp = await page.goto(f"{target}/visao-geral", wait_until='networkidle')
            await page.wait_for_timeout(2000)
            
            # Verifica se há mensagem de erro "Falha no carregamento"
            error_el = await page.locator("text='Falha no carregamento'").count()
            req_failed = await page.locator("text='Request failed with status code 500'").count()
            
            print(f"  Status HTTP da página: {resp.status if resp else 'N/A'}")
            print(f"  Contagem 'Falha no carregamento': {error_el}")
            print(f"  Contagem 'Request failed with status code 500': {req_failed}")

            # Captura screenshot da Visao Geral
            screenshot_vg = SCREENSHOTS_DIR / 'visao_geral_pos_correcao.png'
            await page.screenshot(path=str(screenshot_vg), full_page=True)
            print(f"  📸 Screenshot salva em: {screenshot_vg}")

            # Pega títulos e cards visíveis
            cards = await page.locator("h1, h2, h3, [data-testid]").all_inner_texts()
            print(f"  Elementos chave na tela: {cards[:10]}")

            # 2. Testar /engenharia/obras
            print("\n2. Navegando para /engenharia/obras...")
            await page.goto(f"{target}/engenharia/obras", wait_until='networkidle')
            await page.wait_for_timeout(1000)
            screenshot_eng = SCREENSHOTS_DIR / 'engenharia_obras.png'
            await page.screenshot(path=str(screenshot_eng))
            print(f"  📸 Screenshot salva em: {screenshot_eng}")

            # 3. Testar /agro
            print("\n3. Navegando para /agro...")
            await page.goto(f"{target}/agro", wait_until='networkidle')
            await page.wait_for_timeout(1000)
            screenshot_agro = SCREENSHOTS_DIR / 'agro.png'
            await page.screenshot(path=str(screenshot_agro))
            print(f"  📸 Screenshot salva em: {screenshot_agro}")

            # 4. Testar /logistica
            print("\n4. Navegando para /logistica...")
            await page.goto(f"{target}/logistica", wait_until='networkidle')
            await page.wait_for_timeout(1000)
            screenshot_log = SCREENSHOTS_DIR / 'logistica.png'
            await page.screenshot(path=str(screenshot_log))
            print(f"  📸 Screenshot salva em: {screenshot_log}")

            # 5. Testar /saude
            print("\n5. Navegando para /saude...")
            await page.goto(f"{target}/saude", wait_until='networkidle')
            await page.wait_for_timeout(1000)
            screenshot_saude = SCREENSHOTS_DIR / 'saude.png'
            await page.screenshot(path=str(screenshot_saude))
            print(f"  📸 Screenshot salva em: {screenshot_saude}")

            await browser.close()
    finally:
        server.terminate()
        server.wait()

if __name__ == '__main__':
    asyncio.run(run_validation())
