import os
import re
import time
import httpx
from bs4 import BeautifulSoup
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

SECRET_TOKEN = os.environ.get("MCP_SECRET_TOKEN", "").strip()

mcp = MCPServer("SlovLexPravo")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "sk-SK,sk;q=0.9,en;q=0.8",
}

CACHE_TTL_SEKUNDY = 86400
_CACHE: dict[str, tuple[float, str, BeautifulSoup]] = {}


def _normalizuj_paragraf(paragraf: str) -> str:
    """Zmení vstup ako '§ 14 ods. 2' alebo '§ 14a' na čisté označenie paragrafu ('14', '14a')."""
    text = paragraf.replace("§", "").strip()
    zhoda = re.match(r"^(\d+[a-zA-Z]*)", text)
    return zhoda.group(1) if zhoda else ""


def _vycisti_html_element(element) -> str:
    """Odstráni nepodstatné HTML tagy, rozbalí inline odkazy a vráti čistý text po odsekoch."""
    klon = BeautifulSoup(str(element), "html.parser")
    for sum_tag in klon(["script", "style", "nav", "header", "footer", "noscript", "button", "svg"]):
        sum_tag.decompose()

    for inline in klon.find_all(["a", "span", "strong", "em", "b", "i", "sup", "sub", "u", "small", "font"]):
        inline.unwrap()

    surovy = klon.get_text(separator="\n")
    for biely_znak in ("\xa0", "\u200b", "\u202f", "\ufeff"):
        surovy = surovy.replace(biely_znak, " ")

    # Spojí prípadné zalomenie riadku medzi znakom § a číslom paragrafu (napr. '§\n14' -> '§ 14')
    surovy = re.sub(r"§\s*\n\s*(\d+[a-zA-Z]*)", r"§ \1", surovy)

    riadky = []
    for riadok in surovy.splitlines():
        upraveny = re.sub(r"[ \t]+", " ", riadok).strip()
        if upraveny:
            riadky.append(upraveny)

    return "\n".join(riadky)


def _najdi_blok_paragrafu(soup: BeautifulSoup, cislo_par: str) -> str | None:
    """Vyhľadá HTML blok paragrafu podľa atribútov id alebo name (napr. par14, paragraf-14)."""
    vzor_id = re.compile(rf"^(?:par|paragraf|p)-?{re.escape(cislo_par)}$", re.IGNORECASE)

    for tag in soup.find_all(attrs={"id": vzor_id}):
        text = _vycisti_html_element(tag)
        if len(text) > 40:
            return text
        if tag.parent:
            rodic_text = _vycisti_html_element(tag.parent)
            if 40 < len(rodic_text) < 25000:
                return rodic_text

    for tag in soup.find_all(attrs={"name": vzor_id}):
        if tag.parent:
            rodic_text = _vycisti_html_element(tag.parent)
            if 40 < len(rodic_text) < 25000:
                return rodic_text

    return None


def _extrahuj_paragraf_z_textu(text: str, cislo_par: str) -> str | None:
    """Záložné vyrezanie paragrafu z čistého textu (preskakuje krátke položky v obsahu)."""
    vzor_start = re.compile(
        rf"(?m)^[ \t]*§\s*{re.escape(cislo_par)}(?=\s|$|\.|–|-|:|\()"
    )
    vzor_koniec = re.compile(
        r"(?m)^[ \t]*(?:"
        r"§\s*\d+[a-zA-Z]*|"
        r"Čl\.\s*[IVXLCDM\d]+|"
        r"(?:PRVÁ|DRUHÁ|TRETIA|ŠTVRTÁ|PIATA|ŠIESTA|SIEDMA|ÔSMA|DEVIATA|DESIATA)\s+ČASŤ|"
        r"Príloha\s+č\."
        r")(?=\s|$|\.|–|-|:|\()"
    )

    najlepsi_vysledok: str | None = None

    for zhoda_start in vzor_start.finditer(text):
        zaciatok = zhoda_start.start()
        zvysok = text[zhoda_start.end():]
        zhoda_koniec = vzor_koniec.search(zvysok)

        if zhoda_koniec:
            kandidat = text[zaciatok : zhoda_start.end() + zhoda_koniec.start()].strip()
        else:
            kandidat = text[zaciatok : zaciatok + 10000].strip()

        # Ak ide o plný text paragrafu (nie len jednoriadkový odkaz v obsahu), vráti ho
        if len(kandidat) > 80:
            return kandidat
        if not najlepsi_vysledok:
            najlepsi_vysledok = kandidat

    return najlepsi_vysledok


async def _stiahni_soup(cislo_zakona: str, rok: str) -> tuple[str, BeautifulSoup]:
    """Stiahne HTML predpisu zo Slov-Lexu (s 24-hodinovou vyrovnávacou pamäťou)."""
    cislo = re.sub(r"\D", "", cislo_zakona)
    rok_cisty = re.sub(r"\D", "", rok)
    kluc = f"{rok_cisty}/{cislo}"
    teraz = time.time()

    if kluc in _CACHE:
        cas_ulozenia, ulozena_url, ulozeny_soup = _CACHE[kluc]
        if teraz - cas_ulozenia < CACHE_TTL_SEKUNDY:
            return ulozena_url, ulozeny_soup

    url = f"https://www.slov-lex.sk/ezbierky/pravne-predpisy/SK/ZZ/{rok_cisty}/{cislo}/"
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        odpoved = await client.get(url)
        odpoved.raise_for_status()
        finalna_url = str(odpoved.url)

    soup = BeautifulSoup(odpoved.text, "html.parser")
    _CACHE[kluc] = (teraz, finalna_url, soup)
    return finalna_url, soup


@mcp.tool()
async def nacitaj_paragraf(cislo_zakona: str, rok: str, paragraf: str) -> str:
    """
    Stiahne a očistí konkrétny paragraf zákona zo Slov-Lexu do prehľadného textu.

    Args:
        cislo_zakona: Číslo zákona v Zbierke zákonov (napr. "42" alebo "71").
        rok: Rok vydania zákona (napr. "1994" alebo "1967").
        paragraf: Označenie paragrafu (napr. "14" alebo "14a").
    """
    cislo_par = _normalizuj_paragraf(paragraf)
    if not cislo_par:
        return "Chyba: Zadaj platné označenie paragrafu (napr. '14' alebo '14a')."

    try:
        url, soup = await _stiahni_soup(cislo_zakona, rok)
    except httpx.HTTPStatusError as e:
        return f"Predpis {cislo_zakona}/{rok} Z. z. sa nepodarilo načítať (HTTP {e.response.status_code})."
    except Exception as e:
        return f"Nepodarilo sa načítať predpis {cislo_zakona}/{rok} Z. z.: {e}"

    vysledok = _najdi_blok_paragrafu(soup, cislo_par)
    if not vysledok:
        cely_text = _vycisti_html_element(soup)
        vysledok = _extrahuj_paragraf_z_textu(cely_text, cislo_par)

    if not vysledok:
        cely_text = _vycisti_html_element(soup)
        ukazka_par = [r for r in cely_text.splitlines() if "§" in r][:8]
        return (
            f"Paragraf § {cislo_par} sa v predpise {cislo_zakona}/{rok} Z. z. nenašiel.\n"
            f"Načítaná URL: {url}\n"
            f"Dĺžka textu stránky: {len(cely_text)} znakov\n"
            f"Ukážka riadkov so znakom §: {ukazka_par}"
        )

    nadpis_stranky = soup.title.get_text(strip=True) if soup.title else f"Zákon č. {cislo_zakona}/{rok} Z. z."
    return (
        f"Zdroj: {url}\n"
        f"Predpis: {nadpis_stranky}\n"
        f"{'-' * 60}\n"
        f"{vysledok}"
    )


@mcp.tool()
async def vyhladaj_v_predpise(cislo_zakona: str, rok: str, klucove_slovo: str) -> str:
    """
    Vyhľadá kľúčové slovo v texte zákona na Slov-Lexe a vráti zoznam paragrafov, v ktorých sa nachádza.
    """
    try:
        url, soup = await _stiahni_soup(cislo_zakona, rok)
    except Exception as e:
        return f"Nepodarilo sa načítať predpis {cislo_zakona}/{rok} Z. z.: {e}"

    cely_text = _vycisti_html_element(soup)
    aktualny_par = "Úvodné ustanovenia"
    zhody: list[str] = []
    hladane = klucove_slovo.lower().strip()

    for riadok in cely_text.splitlines():
        if re.match(r"^§\s*\d+[a-zA-Z]*", riadok):
            aktualny_par = riadok[:85]
        if hladane in riadok.lower():
            zhody.append(f"[{aktualny_par}] {riadok}")
            if len(zhody) >= 15:
                break

    if not zhody:
        return f"Výraz '{klucove_slovo}' sa v predpise {cislo_zakona}/{rok} Z. z. ({url}) nenašiel."

    return (
        f"Výsledky hľadania '{klucove_slovo}' v predpise {cislo_zakona}/{rok} Z. z. ({url}):\n\n"
        + "\n".join(zhody)
    )


class ChranenaMCPAplikacia:
    """ASGI obal, ktorý chráni koncový bod /mcp tajným kľúčom v URL ceste."""

    def __init__(self, asgi_app, token: str):
        self.asgi_app = asgi_app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.asgi_app(scope, receive, send)
            return

        cesta = scope.get("path", "")

        if cesta in ("/", "/health"):
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"OK"})
            return

        ocakavana_cesta = f"/mcp/{self.token}" if self.token else "/mcp"
        if cesta != ocakavana_cesta:
            await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"Not Found"})
            return

        upraveny_scope = dict(scope)
        upraveny_scope["path"] = "/mcp"
        await self.asgi_app(upraveny_scope, receive, send)


mcp_asgi = mcp.streamable_http_app(
    stateless_http=True,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
app = ChranenaMCPAplikacia(mcp_asgi, SECRET_TOKEN)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
