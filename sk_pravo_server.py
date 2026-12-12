from datetime import date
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


def _normalizuj_datum(datum: str) -> str:
    """Zmení vstup ako '2025-07-01' alebo '1. 7. 2025' na tvar 'YYYYMMDD'."""
    cisty = datum.strip()
    if not cisty:
        return ""
    if re.fullmatch(r"\d{8}", cisty):
        return cisty
    zhoda_iso = re.fullmatch(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})", cisty)
    if zhoda_iso:
        return f"{zhoda_iso.group(1)}{int(zhoda_iso.group(2)):02d}{int(zhoda_iso.group(3)):02d}"
    zhoda_sk = re.fullmatch(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})", cisty)
    if zhoda_sk:
        return f"{zhoda_sk.group(3)}{int(zhoda_sk.group(2)):02d}{int(zhoda_sk.group(1)):02d}"
    return re.sub(r"\D", "", cisty)


def _vycisti_html_element(element) -> str:
    """Odstráni nepodstatné HTML tagy, rozbalí inline odkazy a vráti čistý text po odsekoch."""
    klon = BeautifulSoup(str(element), "html.parser")
    for sum_tag in klon(["script", "style", "nav", "header", "footer", "noscript", "button", "svg"]):
        sum_tag.decompose()

    # Odstráni obsah (div.obsah) – obsahuje len označenia odsekov bez textu a zhadzoval by extrakciu paragrafu
    for obsah in klon.select("div.obsah, .index_element"):
        obsah.decompose()

    for inline in klon.find_all(["a", "span", "strong", "em", "b", "i", "sup", "sub", "u", "small", "font"]):
        inline.unwrap()

    surovy = klon.get_text(separator="\n")
    for biely_znak in ("\xa0", "\u200b", "\u202f", "\ufeff"):
        surovy = surovy.replace(biely_znak, " ")

    # Spojí zalomenie riadku medzi znakom § a číslom paragrafu (napr. '§\n14' -> '§ 14')
    surovy = re.sub(r"§\s*\n\s*(\d+[a-zA-Z]*)", r"§ \1", surovy)

    riadky = []
    for riadok in surovy.splitlines():
        upraveny = re.sub(r"[ \t]+", " ", riadok).strip()
        if upraveny:
            riadky.append(upraveny)

    return "\n".join(riadky)


def _extrahuj_paragraf_z_textu(text: str, cislo_par: str) -> str | None:
    """Vyreže celý paragraf z čistého textu od jeho nadpisu po začiatok ďalšieho paragrafu."""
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
            kandidat = text[zaciatok : zaciatok + 12000].strip()

        if len(kandidat) > 80:
            return kandidat
        if not najlepsi_vysledok:
            najlepsi_vysledok = kandidat

    return najlepsi_vysledok


async def _over_staticku_url(client: httpx.AsyncClient, url: str) -> BeautifulSoup | None:
    """Stiahne statickú HTML stránku zo Slov-Lexu a overí, že obsahuje text predpisu."""
    try:
        odpoved = await client.get(url)
        if odpoved.status_code != 200:
            return None
        soup = BeautifulSoup(odpoved.text, "html.parser")
        if len(_vycisti_html_element(soup)) > 500:
            return soup
    except httpx.RequestError:
        return None
    return None


async def _stiahni_soup(cislo_zakona: str, rok: str, datum_ucinnosti: str = "") -> tuple[str, BeautifulSoup]:
    """Vyhľadá a stiahne statickú HTML verziu predpisu zo static.slov-lex.sk."""
    cislo = re.sub(r"\D", "", cislo_zakona)
    rok_cisty = re.sub(r"\D", "", rok)
    datum_cisty = _normalizuj_datum(datum_ucinnosti)
    kluc = f"{rok_cisty}/{cislo}/{datum_cisty or 'aktualne'}"
    teraz = time.time()

    if kluc in _CACHE:
        cas_ulozenia, ulozena_url, ulozeny_soup = _CACHE[kluc]
        if teraz - cas_ulozenia < CACHE_TTL_SEKUNDY:
            return ulozena_url, ulozeny_soup

    base_static = f"https://static.slov-lex.sk/static/SK/ZZ/{rok_cisty}/{cislo}"
    dnes = date.today().strftime("%Y%m%d")

    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=20.0) as client:
        # 1. Ak je zadaný konkrétny dátum účinnosti, skús priamo jeho statický súbor
        if datum_cisty:
            priama_url = f"{base_static}/{datum_cisty}.html"
            soup = await _over_staticku_url(client, priama_url)
            if soup:
                _CACHE[kluc] = (teraz, priama_url, soup)
                return priama_url, soup

        kandidati_datumy: set[str] = set()
        kandidati_subory: list[str] = []

        # 2. Prečítaj surový zdrojový kód z www.slov-lex.sk a adresára static.slov-lex.sk
        zdrojove_url = [
            f"https://www.slov-lex.sk/ezbierky/pravne-predpisy/SK/ZZ/{rok_cisty}/{cislo}/",
            f"https://www.slov-lex.sk/pravne-predpisy/SK/ZZ/{rok_cisty}/{cislo}/",
            f"{base_static}/",
        ]

        for z_url in zdrojove_url:
            try:
                resp = await client.get(z_url)
                if resp.status_code != 200:
                    continue
                raw = resp.text

                # Hľadaj odkazy na static.slov-lex.sk/.../*.html
                for subor in re.findall(
                    rf"static/SK/ZZ/{rok_cisty}/{cislo}/([a-zA-Z0-9_.-]+\.html)",
                    raw,
                ):
                    if subor not in kandidati_subory:
                        kandidati_subory.append(subor)

                # Hľadaj 8-miestne dátumy časových verzií (napr. 20250701)
                for d in re.findall(r"\b((?:199\d|20[0-3]\d)(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))\b", raw):
                    if d >= f"{rok_cisty}0101":
                        kandidati_datumy.add(d)
            except httpx.RequestError:
                continue

        # Zoradenie dátumov: najprv platné k dnešnému dňu (od najnovšieho), potom prípadné budúce
        platne_datumy = sorted([d for d in kandidati_datumy if d <= dnes], reverse=True)
        buduce_datumy = sorted([d for d in kandidati_datumy if d > dnes])

        kandidati_url: list[str] = []
        for d in platne_datumy + buduce_datumy:
            u = f"{base_static}/{d}.html"
            if u not in kandidati_url:
                kandidati_url.append(u)

        for subor in kandidati_subory:
            u = f"{base_static}/{subor}"
            if u not in kandidati_url:
                kandidati_url.append(u)

        # Záložné vyhlásené znenie (pre predpisy, ktoré neboli novelizované)
        vyhlasene_url = f"{base_static}/vyhlasene_znenie.html"
        if vyhlasene_url not in kandidati_url:
            kandidati_url.append(vyhlasene_url)

        for test_url in kandidati_url[:15]:
            soup = await _over_staticku_url(client, test_url)
            if soup:
                _CACHE[kluc] = (teraz, test_url, soup)
                return test_url, soup

    raise RuntimeError(
        f"Nepodarilo sa automaticky dohľadať statické HTML znenie na {base_static}/. "
        "Ak poznáš dátum účinnosti poslednej novely, zavolaj nástroj s parametrom datum_ucinnosti='YYYYMMDD'."
    )


@mcp.tool()
async def nacitaj_paragraf(
    cislo_zakona: str,
    rok: str,
    paragraf: str,
    datum_ucinnosti: str = "",
) -> str:
    """
    Stiahne a očistí konkrétny paragraf zákona zo statického archívu Slov-Lexu.

    Args:
        cislo_zakona: Číslo zákona v Zbierke zákonov (napr. "42" alebo "71").
        rok: Rok vydania zákona (napr. "1994" alebo "1967").
        paragraf: Označenie paragrafu (napr. "14" alebo "14a").
        datum_ucinnosti: Voliteľný dátum časového znenia vo formáte YYYYMMDD (napr. "20250701").
    """
    cislo_par = _normalizuj_paragraf(paragraf)
    if not cislo_par:
        return "Chyba: Zadaj platné označenie paragrafu (napr. '14' alebo '14a')."

    try:
        url, soup = await _stiahni_soup(cislo_zakona, rok, datum_ucinnosti=datum_ucinnosti)
    except Exception as e:
        return f"Chyba pri načítaní predpisu {cislo_zakona}/{rok} Z. z.: {e}"

    cely_text = _vycisti_html_element(soup)
    vysledok = _extrahuj_paragraf_z_textu(cely_text, cislo_par)

    if not vysledok:
        return (
            f"Paragraf § {cislo_par} sa v načítanom znení predpisu {cislo_zakona}/{rok} Z. z. nenašiel.\n"
            f"Použitý zdroj: {url}"
        )

    nadpis_stranky = soup.title.get_text(strip=True) if soup.title else f"Zákon č. {cislo_zakona}/{rok} Z. z."
    return (
        f"Zdroj: {url}\n"
        f"Predpis: {nadpis_stranky}\n"
        f"{'-' * 60}\n"
        f"{vysledok}"
    )


@mcp.tool()
async def vyhladaj_v_predpise(
    cislo_zakona: str,
    rok: str,
    klucove_slovo: str,
    datum_ucinnosti: str = "",
) -> str:
    """
    Vyhľadá kľúčové slovo v texte zákona na Slov-Lexe a vráti zoznam paragrafov, v ktorých sa nachádza.
    """
    try:
        url, soup = await _stiahni_soup(cislo_zakona, rok, datum_ucinnosti=datum_ucinnosti)
    except Exception as e:
        return f"Chyba pri načítaní predpisu {cislo_zakona}/{rok} Z. z.: {e}"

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
