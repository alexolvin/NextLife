"""Stage B (П20): скриншоты продакшена /ui/stock/645 после деплоя Фазы 1.7."""

import os
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "http://100.95.195.40:8081/ui/stock/645"  # allow-hardcode: прод-хост stage B
TOKEN = os.environ["NEXTLIFE_WEB_TOKEN"]
OUT = Path("/home/user/myhub/NextLife/.agent/reports/screenshots")  # allow-hardcode: каталог артефактов
OUT.mkdir(parents=True, exist_ok=True)


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for width, height, tag in ((390, 844, "390"), (1366, 900, "1366")):
            ctx = browser.new_context(
                viewport={"width": width, "height": height},
                extra_http_headers={"Authorization": f"Bearer {TOKEN}"},
            )
            page = ctx.new_page()

            page.goto(URL + "#photos", wait_until="networkidle")
            page.wait_for_selector("#gallery-title")
            # Центрируем заголовок: sticky-шапка иначе перекрывает строку
            # «Фото (WxH)» + красную ошибку при скриншоте.
            page.evaluate(
                "document.getElementById('gallery-title').scrollIntoView({block: 'center'})"
            )
            page.wait_for_timeout(300)
            page.screenshot(path=str(OUT / f"prod645-photos-{tag}.png"), full_page=False)

            if tag == "390":
                # переход на нарушающее фото 2 (800×392 < 800×600) — красная граница
                page.locator("[data-testid='thumb-item-1']").click()
                page.wait_for_timeout(400)
                title = page.locator("#gallery-title").inner_text()
                badge = page.locator("#gallery-size-error")
                print(f"slide2 title={title!r} badge_visible={badge.is_visible()} "
                      f"badge_text={badge.inner_text()!r}")
                # Правило владельца 15.12: замер парных элементов (кегль,
                # начертание, цвет, переносы, выравнивание по центру строки).
                metrics = page.evaluate("""() => {
                    const t = document.getElementById('gallery-title');
                    const e = document.getElementById('gallery-size-error');
                    const cs = el => { const s = getComputedStyle(el);
                        return {fontSize: s.fontSize, fontWeight: s.fontWeight,
                                color: s.color, whiteSpace: s.whiteSpace}; };
                    const tr = t.getBoundingClientRect();
                    const er = e.getBoundingClientRect();
                    const dy = Math.abs((tr.top + tr.height / 2) - (er.top + er.height / 2));
                    // Коррекция 4: baseline-совмещение — top-дельты коробок и
                    // текстовых Range'ов (≈0 при равной высоте коробок).
                    const rangeTop = el => {
                        const r = document.createRange();
                        r.selectNodeContents(el);
                        return r.getBoundingClientRect().top;
                    };
                    return {title: cs(t), error: cs(e),
                            centerYDeltaPx: +dy.toFixed(1), sameLine: dy < 4,
                            topDeltaPx: +(tr.top - er.top).toFixed(1),
                            rangeTopDeltaPx: +(rangeTop(t) - rangeTop(e)).toFixed(1),
                            titleBoxH: +tr.height.toFixed(1),
                            errBoxH: +er.height.toFixed(1)};
                }""")
                print(f"measure-390: {metrics}")
                # Коррекция 3: жёлтый значок-маркер на миниатюре нарушающего фото.
                mark = page.locator("[data-testid='photo-size-mark-1']")
                print(f"thumb-marker-2 title={mark.get_attribute('title')!r}")
                page.evaluate(
                    "document.getElementById('gallery-title').scrollIntoView({block: 'center'})"
                )
                page.wait_for_timeout(300)
                page.screenshot(path=str(OUT / "prod645-photos-violation-390.png"),
                                full_page=False)

                page.goto(URL + "#listings", wait_until="networkidle")
                page.wait_for_selector("[data-testid^='listing-photo']")
                # Красная ошибка на карточке объявления — в кадр.
                page.evaluate(
                    "document.querySelector('[data-testid=\"listing-photo-size-error\"]')"
                    ".scrollIntoView({block: 'center'})"
                )
                page.wait_for_timeout(300)
                page.screenshot(path=str(OUT / "prod645-listings-390.png"), full_page=False)

            ctx.close()
        browser.close()
    print("OK screenshots:", sorted(x.name for x in OUT.glob("prod645-*")))


if __name__ == "__main__":
    main()