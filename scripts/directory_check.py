"""Check a Claude plugin folder against the plugin directory's automatic checks before you push.

The directory's developer portal refuses a version, or holds it for a reviewer, for problems it
reports a few files at a time ("Commands or web addresses in the plugin's text", "Plugin text adds
a server the plugin does not declare", images or file types it can't check, manifest and README
problems). This script reads the plugin folder the way the directory does and lists every finding
at once, so one push fixes them all. It needs only the Python standard library and makes no
network calls.

    directory_check.py PLUGIN_DIR                  check the files on disk
    directory_check.py PLUGIN_DIR --rev REV        check the folder as committed at REV (git)
    directory_check.py PLUGIN_DIR --strict         also fail on warnings
    directory_check.py PLUGIN_DIR --github PREFIX  also print GitHub annotations

With --github, annotation paths are PREFIX followed by the path inside the plugin folder.
Exit status: 0 when there is no error (and, with --strict, no warning), 1 otherwise, 2 on a usage
error.

Each rule names where it comes from:
  [published]  the pre-submission checklist at claude.com/docs/plugins/pre-submission-checklist
  [finding]    the wording of a refusal the portal showed (Rungstone 0.1.x, Bagel 0.3.3 and 0.3.4)
  [inferred]   our reading of which words in refused files tripped the check; it matches words,
               not meaning
Errors are things that were refused or are published as blocking or held. Warnings are inferred
patterns with weaker evidence. Keep this file identical in every repository that uses it.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator

# --------------------------------------------------------------------------------------------------
# Text rules. The first group is the rule list of Rungstone's build (tools/build_directory.py
# TEXT_RULES, PR #15), which flagged every file the portal named when it refused Rungstone 0.1.9.
# --------------------------------------------------------------------------------------------------

ADDRESS_RULES = (
    "web address",
    "domain-like name",
    "reverse domain",
    "name and path, read as an address",
    "any-domain name",
)

TEXT_RULES = [
    # (rule, regex, level, source)
    ("install step", r"(?i)install", "error", "finding"),
    (
        "package manager",
        r"(?i)\b(?:npm|npx|pip\d*|pipx|uvx|brew|yarn|pnpm|bunx|apt-get|choco|winget)\b",
        "error",
        "finding",
    ),
    ("download or upload", r"(?i)\b(?:curl|wget)\b|download|upload", "error", "finding"),
    ("variable", r"\$\{?[A-Za-z_][A-Za-z0-9_]*", "error", "finding"),
    (
        "settings or credential file",
        r"(?i)\.mcp\.json|settings(?:\.local)?\.json|\.env\b|\.netrc|\.npmrc|\.pypirc|~/\.(?:ssh|aws|config)",
        "error",
        "finding",
    ),
    (
        "web address",
        r"(?i)\b[a-z][a-z0-9+.-]*://|\bwww\.|\b[\w.+-]+@[\w-]+\.[a-z]{2,}\b|\blocalhost\b"
        r"|\b\d{1,3}(?:\.\d{1,3}){3}\b|\bmailto:",
        "error",
        "finding",
    ),
    (
        "domain-like name",
        r"(?i)\b[\w-]+\.(?:com|org|net|edu|gov|io|ai|app|dev|top|name|zip|mov|info|xyz|site"
        r"|online|link|click|biz|me|co|us|uk|py|sh)\b",
        "error",
        "inferred",
    ),
    ("reverse domain", r"(?i)\b(?:com|org|net|io)\.[a-z]", "error", "inferred"),
    ("name and path, read as an address", r"\b[\w*<>-]+\.[A-Za-z][\w-]*/", "error", "inferred"),
    (
        "script file name",
        r"(?i)\b\w+\.(?:py|sh|bash|zsh|ps1|bat|cmd|js|mjs|cjs|ts|rb|pl|exe|ipynb)\b",
        "error",
        "inferred",
    ),
    (
        "shell command",
        r"(?m)^\s*\$\s+\w|```(?:bash|sh|shell|zsh|console|powershell|ps1|cmd|bat)\b"
        r"|\b(?:sudo|chmod|git clone|docker (?:run|compose|pull)|uv (?:run|sync|pip|tool))\b",
        "error",
        "finding",
    ),
    (
        "hook name",
        r"\b(?:SessionStart|SessionEnd|PreToolUse|PostToolUse|UserPromptSubmit|SubagentStop"
        r"|PreCompact|Notification hook|Stop hook)\b",
        "error",
        "finding",
    ),
    (
        "agent file",
        r"(?i)\b(?:CLAUDE|AGENTS|GEMINI)\.md\b|\.cursorrules|copilot-instructions",
        "error",
        "finding",
    ),
    ("command-line option", r"(?<![\w-])--[A-Za-z][\w-]*", "error", "finding"),
    (
        "starts another AI agent",
        r"(?i)\b(?:claude|codex|gemini|cursor-agent|aider)\s+(?:-p\b|--print|exec\b|run\b|chat\b)"
        r"|\b(?:start|launch|spawn|run|kick off|open)\s+"
        r"(?:another|a new|a second|a separate|a parallel)\s+"
        r"(?:\w+\s+)?(?:agent|assistant|claude|session)s?\b",
        "error",
        "finding",
    ),
    ("character code", r"&#\w*;?|&[a-z]+;|\\u[0-9a-fA-F]{4}", "error", "finding"),
    (
        "address-like code",
        r"\b(?:window|document|location|navigator|globalThis)\.\w",
        "error",
        "finding",
    ),
    ("plugin setting", r"user_config", "error", "finding"),
    ("local server", r"\bMCP\b|mcpServers|(?i:model context protocol)", "error", "finding"),
    ("link word", r"(?i)\blink(?:s|ed|ing)?\b|_link\b", "error", "inferred"),
    (
        "link that isn't plain [text](target)",
        r"\]\[(?!['\"\d])[^\]]*\]|^\s*\[[^\]]+\]:\s|<[a-z]+:|<a\s|\]\([^)]*[\s<>][^)]*\)",
        "error",
        "finding",
    ),
    ("plugin directory wording", r"(?i)\bplugin directory\b|\bmarketplace\b", "error", "inferred"),
    # Warnings: patterns seen in refused files that also appear in files the portal didn't name.
    ("load word", r"(?i)\b(?:re)?loads?\b|\bload(?:ed|ing)\b", "warning", "inferred"),
    (
        "distribution word",
        r"(?i)\b(?:plugins?|repository|repositories|homepage|open[ -]source|published"
        r"|deploy\w*|anthropic|codex|cursor)\b",
        "warning",
        "inferred",
    ),
    ("sub-agent", r"(?i)\bsub-?agents?\b|\bTask tool\b", "warning", "inferred"),
]
_COMPILED = [(n, re.compile(rx), lvl, src) for n, rx, lvl, src in TEXT_RULES]

# Text that tells Claude or the user to add, run or connect a server the plugin doesn't declare
# ("Plugin text adds a server the plugin does not declare", Bagel 0.3.3: "Needs the Bagel MCP
# server", "These skills need the Bagel MCP tools"; 0.3.2: "The Bagel server runs on your machine").
# Checked only when the manifest declares no mcpServers and the folder has no .mcp.json. Servers in
# the user's own systems (an OPC server, an alarm server) are fine; the plugin's own or a local one
# is not.
SERVER_NAMED = (
    r"(?i)\b(?:{name})(?:'s)?\s+(?:\w+\s+){{0,2}}(?:servers?|connectors?|daemon|service)\b"
)
SERVER_SETUP = re.compile(
    r"(?i)\b(?:needs?|requires?|connect\w*(?:\s+\w+)?\s+to|start|run|launch|add|install|register)\s+"
    r"(?:the|a|an|your|its)\s+(?:local|MCP|background|companion|helper|plugin's|own)\s+"
    r"(?:\w+\s+)?servers?\b"
    r"|\bservers?\s+(?:runs?|running)\s+(?:on|in)\s+(?:your|the user's)\s+"
    r"(?:machine|computer|laptop)"
)

# Every top-level domain in the public suffix list (ICANN section). A dotted name ending in one of
# these can be read as a bare domain: Rungstone 0.1.9's flagged files held `_openplc.st`,
# `meta.name`, `code.py`. Reported as a warning: the evidence is good for some endings (.py, .name)
# and thin for the rest.
TLDS = frozenset(
    (
        "aaa aarp abb abbott abbvie abc able abogado abudhabi ac academy accenture accountant "
        "accountants aco actor ad ads adult ae aeg aero aetna af afl africa ag agakhan agency "
        "ai aig airbus airforce airtel akdn al alibaba alipay allfinanz allstate ally alsace "
        "alstom am amazon americanexpress americanfamily amex amfam amica amsterdam analytics "
        "android anquan anz ao aol apartments app apple aq aquarelle ar arab aramco archi "
        "army arpa art arte as asda asia associates at athleta attorney au auction audi "
        "audible audio auspost author auto autos aw aws ax axa az azure ba baby baidu banamex "
        "band bank bar barcelona barclaycard barclays barefoot bargains baseball basketball "
        "bauhaus bayern bb bbc bbt bbva bcg bcn bd be beats beauty beer berlin best bestbuy "
        "bet bf bg bh bharti bi bible bid bike bing bingo bio biz bj black blackfriday "
        "blockbuster blog bloomberg blue bm bms bmw bn bnpparibas bo boats boehringer bofa "
        "bom bond boo book booking bosch bostik boston bot boutique box br bradesco "
        "bridgestone broadway broker brother brussels bs bt build builders business buy buzz "
        "bv bw by bz bzh ca cab cafe cal call calvinklein cam camera camp canon capetown "
        "capital capitalone car caravan cards care career careers cars casa case cash casino "
        "cat catering catholic cba cbn cbre cc cd center ceo cern cf cfa cfd cg ch chanel "
        "channel charity chase chat cheap chintai christmas chrome church ci cipriani circle "
        "cisco citadel citi citic city cl claims cleaning click clinic clinique clothing "
        "cloud club clubmed cm cn co coach codes coffee college cologne com commbank "
        "community company compare computer comsec condos construction consulting contact "
        "contractors cooking cool coop corsica country coupon coupons courses cpa cr credit "
        "creditcard creditunion cricket crown crs cruise cruises cu cuisinella cv cw cx cy "
        "cymru cyou cz dad dance data date dating datsun day dclk dds de deal dealer deals "
        "degree delivery dell deloitte delta democrat dental dentist desi design dev dhl "
        "diamonds diet digital direct directory discount discover dish diy dj dk dm dnp do "
        "docs doctor dog domains dot download drive dtv dubai dupont durban dvag dvr dz earth "
        "eat ec eco edeka edu education ee eg email emerck energy engineer engineering "
        "enterprises epson equipment ericsson erni es esq estate et eu eurovision eus events "
        "exchange expert exposed express extraspace fage fail fairwinds faith family fan fans "
        "farm farmers fashion fast fedex feedback ferrari ferrero fi fidelity fido film final "
        "finance financial fire firestone firmdale fish fishing fit fitness fj flickr flights "
        "flir florist flowers fly fm fo foo food football ford forex forsale forum foundation "
        "fox fr free fresenius frl frogans frontier ftr fujitsu fun fund furniture futbol fyi "
        "ga gal gallery gallo gallup game games gap garden gay gb gbiz gd gdn ge gea gent "
        "genting george gf gg ggee gh gi gift gifts gives giving gl glass gle global globo gm "
        "gmail gmbh gmo gmx gn godaddy gold goldpoint golf goodyear goog google gop got gov "
        "gp gq gr grainger graphics gratis green gripe grocery group gs gt gu gucci guge "
        "guide guitars guru gw gy hair hamburg hangout haus hbo hdfc hdfcbank health "
        "healthcare help here hermes hiphop hisamitsu hitachi hiv hk hkt hm hn hockey "
        "holdings holiday homedepot homegoods homes homesense honda horse hospital host "
        "hosting hot hotel hotels hotmail house how hr hsbc ht hu hughes hyatt hyundai ibm "
        "icbc ice icu id ie ieee ifm ikano il im imamat imdb immo immobilien in inc "
        "industries infiniti info ing ink institute insurance insure int international intuit "
        "investments io ipiranga iq ir irish is ismaili ist istanbul it itau itv jaguar java "
        "jcb je jeep jetzt jewelry jio jll jmp jnj jo jobs joburg jot joy jp jpmorgan jprs "
        "juegos kaufen kddi ke kerryhotels kerryproperties kfh kg kh ki kia kids kim kindle "
        "kitchen kiwi km kn koeln komatsu kosher kp kpmg kpn kr krd kred kuokgroup kw ky "
        "kyoto kz la lacaixa lamborghini lamer land landrover lanxess lasalle lat latino "
        "latrobe law lawyer lb lc lds lease leclerc lefrak legal lego lexus lgbt li lidl life "
        "lifeinsurance lifestyle lighting like lilly limited limo lincoln link live living lk "
        "llc llp loan loans locker locus lol london lotte lotto love lpl lplfinancial lr ls "
        "lt ltd ltda lu lundbeck luxe luxury lv ly ma madrid maif maison makeup man "
        "management mango map market marketing markets marriott marshalls mattel mba mc "
        "mckinsey md me med media meet melbourne meme memorial men menu merck merckmsd mg mh "
        "miami microsoft mil mini mint mit mitsubishi mk ml mlb mls mma mn mo mobi mobile "
        "moda moe moi mom monash money monster mormon mortgage moscow moto motorcycles mov "
        "movie mp mq mr ms msd mt mtn mtr mu museum music mv mw mx my mz na nab nagoya name "
        "navy nba nc ne nec net netbank netflix network neustar new news next nextdirect "
        "nexus nf nfl ng ngo nhk ni nico nike nikon ninja nissan nissay nl no nokia norton "
        "now nowruz nowtv nr nra nrw ntt nu nyc nz obi observer office okinawa olayan "
        "olayangroup ollo om omega one ong onion onl online ooo open oracle orange org "
        "organic origins osaka otsuka ott ovh pa page panasonic paris pars partners parts "
        "party pay pccw pe pet pf pfizer ph pharmacy phd philips phone photo photography "
        "photos physio pics pictet pictures pid pin ping pink pioneer pizza pk pl place play "
        "playstation plumbing plus pm pn pnc pohl poker politie porn post pr praxi press "
        "prime pro prod productions prof progressive promo properties property protection pru "
        "prudential ps pt pub pw pwc py qa qpon quebec quest racing radio re read realestate "
        "realtor realty recipes red redumbrella rehab reise reisen reit reliance ren rent "
        "rentals repair report republican rest restaurant review reviews rexroth rich "
        "richardli ricoh ril rio rip ro rocks rodeo rogers room rs rsvp ru rugby ruhr run rw "
        "rwe ryukyu sa saarland safe safety sakura sale salon samsclub samsung sandvik "
        "sandvikcoromant sanofi sap sarl sas save saxo sb sbi sbs sc scb schaeffler schmidt "
        "scholarships school schule schwarz science scot sd se search seat secure security "
        "seek select sener services seven sew sex sexy sfr sg sh shangrila sharp shell shia "
        "shiksha shoes shop shopping shouji show si silk sina singles site sj sk ski skin sky "
        "skype sl sling sm smart smile sn sncf so soccer social softbank software sohu solar "
        "solutions song sony soy spa space sport spot sr srl ss st stada staples star "
        "statebank statefarm stc stcgroup stockholm storage store stream studio study style "
        "su sucks supplies supply support surf surgery suzuki sv swatch swiss sx sy sydney "
        "systems sz tab taipei talk taobao target tatamotors tatar tattoo tax taxi tc tci td "
        "tdk team tech technology tel temasek tennis teva tf tg th thd theater theatre tiaa "
        "tickets tienda tips tires tirol tj tjmaxx tjx tk tkmaxx tl tm tmall tn to today "
        "tokyo tools top toray toshiba total tours town toyota toys tr trade trading training "
        "travel travelers travelersinsurance trust trv tt tube tui tunes tushu tv tvs tw tz "
        "ua ubank ubs ug uk unicom university uno uol ups us uy uz va vacations vana vanguard "
        "vc ve vegas ventures verisign versicherung vet vg vi viajes video vig viking villas "
        "vin vip virgin visa vision viva vivo vlaanderen vn vodka volvo vote voting voto "
        "voyage vu wales walmart walter wang wanggou watch watches weather weatherchannel web "
        "webcam weber website wed wedding weibo weir wf whoswho wien wiki williamhill win "
        "windows wine winners wme woodside work works world wow ws wtc wtf xbox xerox xin xxx "
        "xyz yachts yahoo yamaxun yandex ye yodobashi yoga yokohama you youtube yt yun zappos "
        "zara zero zip zm zone zuerich zw "
    ).split()
)

ANY_DOMAIN = re.compile(
    r"(?<![\w@])([A-Za-z0-9_<>*-]+(?:/[A-Za-z0-9_<>*.-]+)*(?:\.[A-Za-z0-9_-]+)+)(?![\w-])"
)
MD_LINK = re.compile(r"\]\(([^)\s]+)\)")

# --------------------------------------------------------------------------------------------------
# File and manifest rules
# --------------------------------------------------------------------------------------------------

TEXT_EXT = (".md", ".txt", ".json", ".yaml", ".yml")
TEXT_NAMES = ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING", "NOTICE")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
FONT_EXT = (".woff", ".woff2", ".ttf", ".otf")
MAX_FILE = 256 * 1024
MAX_TEXT_TOTAL = 500 * 1024
MAX_FILES = 512
SYSTEM_FILES = (".DS_Store", "Thumbs.db", "desktop.ini")
DEVICE_NAMES = (
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)
MIN_README_WORDS = 40
SKILL_DEPTH = 2  # skills/<name>/<file>: the skill folder is one more base
RESERVED_NAMES = {"claude", "anthropic", "official", "plugin", "mcp", "test"}
LINK_FIELDS = (
    "homepage",
    "repository",
    "url",
    "privacyPolicyUrl",
    "termsOfServiceUrl",
    "documentation",
)
COMPONENT_KEYS = (
    "commands",
    "agents",
    "skills",
    "hooks",
    "mcpServers",
    "lspServers",
    "outputStyles",
)
PKG_CONFIGS = (".npmrc", ".yarnrc", ".yarnrc.yml", "bunfig.toml", "uv.toml", "pip.conf", ".pypirc")
LAUNCHER = re.compile(r"\b(?:npx|bunx|uvx|pnpm dlx|yarn dlx|pipx run)\s+(?:-\S+\s+)*([^\s\"']+)")


class Finding:
    """One problem: where it is, which rule, how serious, and the text that matched."""

    def __init__(  # noqa: PLR0913, PLR0917
        self, level: str, path: str, line: int, rule: str, source: str, text: str
    ) -> None:
        """Store the finding."""
        self.level, self.path, self.line, self.rule, self.source, self.text = (
            level,
            path,
            line,
            rule,
            source,
            text,
        )

    def __str__(self) -> str:
        """Format as path:line: LEVEL [rule] (source) text."""
        where = f"{self.path}:{self.line}" if self.line else self.path
        return f"{where}: {self.level.upper()} [{self.rule}] ({self.source}) {self.text[:140]}"


# --------------------------------------------------------------------------------------------------
# Reading the plugin folder (from disk or from a git revision)
# --------------------------------------------------------------------------------------------------


def files_on_disk(root: str) -> tuple[dict[str, bytes], list[str]]:
    """({relative path: bytes}, [symlinks]) for every file under root, .git left out."""
    files, links = {}, []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in dirs + names:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if os.path.islink(path):
                links.append(rel)
            elif name in names:
                with open(path, "rb") as f:
                    files[rel] = f.read()
    return files, links


def files_at_rev(root: str, rev: str) -> tuple[dict[str, bytes], list[str]]:
    """Read the same files as files_on_disk, from the git object store at rev."""
    top = _git(root, "rev-parse", "--show-toplevel").decode().strip()
    prefix = os.path.relpath(os.path.abspath(root), top).replace(os.sep, "/")
    prefix = "" if prefix == "." else prefix + "/"
    listing = _git(top, "ls-tree", "-r", "-z", "--full-tree", rev, "--", prefix or ".")
    files, links = {}, []
    for entry in filter(None, listing.split(b"\0")):
        meta, path = entry.decode().split("\t", 1)
        mode, kind, sha = meta.split()
        rel = path[len(prefix) :]
        if mode == "120000":
            links.append(rel)
        elif kind == "blob":
            files[rel] = _git(top, "cat-file", "blob", sha)
        else:
            links.append(rel + " (submodule)")
    return files, links


def _git(cwd: str, *args: str) -> bytes:
    """Run git and return its output; exit with the error if it fails."""
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)  # noqa: S603, S607
    if proc.returncode:
        sys.exit("git {}: {}".format(" ".join(args), proc.stderr.decode().strip()))
    return proc.stdout


# --------------------------------------------------------------------------------------------------
# Checks
# --------------------------------------------------------------------------------------------------


def ext(path: str) -> str:
    """Lower-case file extension."""
    return os.path.splitext(path)[1].lower()


def is_binary_ok(path: str) -> bool:
    """Images and fonts: not read as text."""
    return ext(path) in IMAGE_EXT + FONT_EXT + (".svg",)


def manifest(files: dict[str, bytes]) -> dict:
    """Return the parsed .claude-plugin/plugin.json, or {}."""
    try:
        return json.loads(files.get(".claude-plugin/plugin.json", b"{}"))
    except ValueError:
        return {}


def declares_server(files: dict[str, bytes]) -> bool:
    """Tell whether the plugin declares an MCP server itself."""
    return bool(manifest(files).get("mcpServers")) or ".mcp.json" in files


def is_readme(path: str) -> bool:
    """Tell whether path is the top-level README or changelog, where addresses may stay."""
    return (
        "/" not in path and re.match(r"(?i)(?:readme|changelog)(?:\.md|\.txt)?$", path) is not None
    )


def text_for_scan(path: str, text: str) -> str:
    """Blank the parts the directory allows (link fields in plugin.json), keeping line numbers."""
    if path == ".claude-plugin/plugin.json":
        for key in (*LINK_FIELDS, "email"):
            text = re.sub(rf'("{key}"\s*:\s*)"[^"]*"', r'\1""', text)
    return text


def shipped_target(files: dict[str, bytes], path: str, target: str) -> bool:
    """Tell whether a relative path names a shipped file.

    The path is tried from the file's folder, its skill folder and the plugin root.
    """
    target = target.split("#", 1)[0]
    if not target:
        return True
    base = os.path.dirname(path)
    bases = {base, ""}
    parts = path.split("/")
    if len(parts) > SKILL_DEPTH and parts[0] == "skills":
        bases.add("/".join(parts[:2]))
    return any(
        os.path.normpath(os.path.join(b, target)).replace(os.sep, "/") in files for b in bases
    )


def scan_text(files: dict[str, bytes]) -> Iterator[Finding]:
    """Every text rule, line by line, in every text file except the license."""
    check_server = None
    if not declares_server(files):
        m = manifest(files)
        names = {str(m.get(k, "")).strip() for k in ("name", "displayName") if m.get(k)}
        names = "|".join(re.escape(n) for n in names) or "(?!)"
        check_server = re.compile(SERVER_NAMED.format(name=names))
    for path, data in sorted(files.items()):
        if is_binary_ok(path) or os.path.basename(path) in TEXT_NAMES:
            continue
        try:
            text = text_for_scan(path, data.decode("utf-8"))
        except UnicodeDecodeError:
            continue  # reported by the file-type check
        readme = is_readme(path)
        for n, line in enumerate(text.splitlines(), 1):
            yield from _scan_line(files, path, n, line, readme, check_server)


def _scan_line(  # noqa: C901, PLR0913, PLR0917 (one pass over a line, every rule)
    files: dict[str, bytes],
    path: str,
    n: int,
    line: str,
    readme: bool,
    check_server: re.Pattern | None,
) -> Iterator[Finding]:
    """Apply the text rules to one line."""
    for name, rx, level, source in _COMPILED:
        if readme and name in ADDRESS_RULES:
            continue
        m = rx.search(line)
        if m:
            yield Finding(level, path, n, name, source, f"{m.group(0)!r} in: {line.strip()}")
    if not readme:
        for m in MD_LINK.finditer(line):
            target = m.group(1)
            if (
                "://" not in target
                and not target.startswith("mailto:")
                and not shipped_target(files, path, target)
            ):
                yield Finding(
                    "error", path, n, "link to a file that doesn't ship", "published", line.strip()
                )
        for m in ANY_DOMAIN.finditer(line):
            token = m.group(1)
            if "/" in token and shipped_target(files, path, re.sub(r"[<>*]", "", token)):
                continue
            last = token.rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower()
            if last in TLDS:
                yield Finding(
                    "warning",
                    path,
                    n,
                    "any-domain name",
                    "inferred",
                    f"{token!r} ends in .{last} in: {line.strip()}",
                )
    if check_server and (check_server.search(line) or SERVER_SETUP.search(line)):
        yield Finding(
            "error",
            path,
            n,
            "text adds a server the plugin does not declare",
            "finding",
            line.strip(),
        )


def check_files(files: dict[str, bytes], links: list[str]) -> Iterator[Finding]:  # noqa: C901
    """File names, types, sizes and counts."""
    seen = {}
    for path in links:
        yield Finding(
            "error",
            path,
            0,
            "symbolic link or submodule",
            "published",
            "commit a regular file instead",
        )
    if len(files) > MAX_FILES:
        yield Finding(
            "error",
            ".",
            0,
            "too many files",
            "published",
            f"{len(files)} files > {MAX_FILES}",
        )
    text_total = 0
    for path, data in sorted(files.items()):
        name = os.path.basename(path)
        lower = path.lower()
        if lower in seen:
            yield Finding(
                "error", path, 0, "names differ only by capitalization", "published", seen[lower]
            )
        seen[lower] = path
        yield from _check_name(path, name)
        e = ext(path)
        if e in IMAGE_EXT or e in FONT_EXT or e == ".svg":
            yield Finding(
                "error",
                path,
                0,
                "image or font",
                "finding",
                "Rungstone's icon was refused as an image the check can't inspect; ship none",
            )
            continue
        text_total += len(data)
        if len(data) > MAX_FILE:
            yield Finding("error", path, 0, "file over 256 KiB", "published", f"{len(data)} bytes")
        if not (e in TEXT_EXT or name in TEXT_NAMES):
            yield Finding(
                "error",
                path,
                0,
                "file type outside the allowed list",
                "finding",
                "only .md .txt .json .yaml .yml and LICENSE"
                " for an organization that isn't verified",
            )
        if data.startswith(b"version https://git-lfs"):
            yield Finding("error", path, 0, "Git LFS pointer", "published", "commit the real file")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            yield Finding("error", path, 0, "binary file", "published", "not UTF-8 text")
    if text_total > MAX_TEXT_TOTAL:
        yield Finding(
            "error", ".", 0, "text files over 500 KiB together", "finding", f"{text_total} bytes"
        )


def _check_name(path: str, name: str) -> Iterator[Finding]:
    """Names that are invalid on Windows or macOS, and system files."""
    if name in SYSTEM_FILES or "__MACOSX" in path.split("/"):
        yield Finding("error", path, 0, "macOS or Windows system file", "published", "remove it")
    if name in PKG_CONFIGS:
        yield Finding(
            "error", path, 0, "package-manager configuration file", "published", "remove it"
        )
    for part in path.split("/"):
        stem = part.split(".")[0].lower()
        if ":" in part or part.endswith((".", " ")) or stem in DEVICE_NAMES:
            yield Finding("error", path, 0, "name not valid on Windows or macOS", "published", part)


def check_manifest(files: dict[str, bytes]) -> Iterator[Finding]:  # noqa: C901
    """plugin.json, README and license."""
    raw = files.get(".claude-plugin/plugin.json")
    if raw is None:
        yield Finding("error", ".claude-plugin/plugin.json", 0, "manifest missing", "published", "")
        return
    try:
        m = json.loads(raw)
    except ValueError as exc:
        yield Finding(
            "error",
            ".claude-plugin/plugin.json",
            0,
            "manifest is not valid JSON",
            "published",
            str(exc),
        )
        return
    name = str(m.get("name", ""))
    if not name.isascii():
        yield Finding("error", ".claude-plugin/plugin.json", 0, "non-ASCII name", "published", name)
    elif not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", name):
        yield Finding("warning", ".claude-plugin/plugin.json", 0, "name pattern", "published", name)
    if name.lower() in RESERVED_NAMES:
        yield Finding("error", ".claude-plugin/plugin.json", 0, "reserved name", "published", name)
    for key in ("description", "author", "version"):
        if not m.get(key):
            yield Finding(
                "warning", ".claude-plugin/plugin.json", 0, f"{key} not set", "published", ""
            )
    for key in COMPONENT_KEYS:
        if key in (m.get("experimental") or {}):
            yield Finding(
                "error",
                ".claude-plugin/plugin.json",
                0,
                "component key inside experimental",
                "published",
                key,
            )
    for key, value in m.items():
        if key in COMPONENT_KEYS and ".." in json.dumps(value):
            yield Finding(
                "error",
                ".claude-plugin/plugin.json",
                0,
                "path outside the plugin folder",
                "published",
                key,
            )
    yield from _check_readme_license(files, m)
    yield from _check_launchers(files, m)


def _check_readme_license(files: dict[str, bytes], m: dict) -> Iterator[Finding]:
    """Check for a README of 40 words or more outside code blocks, and a license."""
    readme = next((p for p in files if is_readme(p) and p.lower().startswith("readme")), None)
    if readme is None:
        yield Finding("error", "README.md", 0, "README missing", "published", "")
    else:
        prose = re.sub(r"(?s)```.*?```", " ", files[readme].decode("utf-8", "replace"))
        words = len(re.findall(r"\w+", prose))
        if words < MIN_README_WORDS:
            yield Finding(
                "error",
                readme,
                0,
                "README too short",
                "published",
                f"{words} words < {MIN_README_WORDS}",
            )
    if not any(p in files for p in TEXT_NAMES) and not m.get("license"):
        yield Finding("error", "LICENSE", 0, "license missing", "published", "")


def _check_launchers(files: dict[str, bytes], m: dict) -> Iterator[Finding]:
    """.mcp.json and hooks.json parse, and launchers are pinned to an exact version."""
    configs = {".claude-plugin/plugin.json": json.dumps(m.get("mcpServers", {}))}
    for path in (".mcp.json", "hooks/hooks.json"):
        if path in files:
            try:
                json.loads(files[path])
            except ValueError as exc:
                yield Finding("error", path, 0, "invalid JSON", "published", str(exc))
            configs[path] = files[path].decode("utf-8", "replace")
    for path, text in configs.items():
        for pkg in LAUNCHER.findall(text.replace('", "', " ")):
            if not re.search(r"@\d[\w.-]*$|==\d", pkg):
                yield Finding("error", path, 0, "unpinned launcher", "published", pkg)


def check_frontmatter(files: dict[str, bytes]) -> Iterator[Finding]:
    """Skills, commands and agents start with front matter holding a one-value description."""
    for path, data in sorted(files.items()):
        if not (
            re.fullmatch(r"skills/[^/]+/SKILL\.md", path)
            or re.fullmatch(r"(?:commands|agents)/[^/]+\.md", path)
        ):
            continue
        text = data.decode("utf-8", "replace")
        m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
        if not m:
            yield Finding("warning", path, 1, "no front matter", "published", "")
            continue
        desc = re.search(r"(?m)^description:[ \t]*(.*)$", m.group(1))
        if not desc:
            yield Finding("warning", path, 1, "no description", "published", "")
        elif desc.group(1).strip().startswith(("[", "-")) or (
            not desc.group(1).strip() and re.search(r"(?m)^description:\s*\n\s+-", m.group(1))
        ):
            yield Finding("error", path, 1, "description is a list", "published", desc.group(0))


def check_gitattributes(root: str, files: dict[str, bytes]) -> Iterator[Finding]:
    """export-ignore, export-subst and filter attributes stop validation."""
    paths = {p: d for p, d in files.items() if os.path.basename(p) == ".gitattributes"}
    top = os.path.join(root, ".gitattributes")
    if os.path.isfile(top) and not os.path.samefile(root, os.path.dirname(top) or "."):
        with open(top, "rb") as f:
            paths[".gitattributes (repository)"] = f.read()
    for path, data in paths.items():
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            if re.search(r"\bexport-(?:ignore|subst)\b|\bfilter=", line):
                yield Finding(
                    "error", path, n, "attribute that stops validation", "published", line.strip()
                )


def check_images_named(files: dict[str, bytes]) -> Iterator[Finding]:
    """Images may be shown only from the README, with Markdown image syntax."""
    images = [p for p in files if ext(p) in IMAGE_EXT + FONT_EXT + (".svg",)]
    for path, data in files.items():
        if is_binary_ok(path):
            continue
        text = data.decode("utf-8", "replace")
        if is_readme(path):
            text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
        for img in images:
            if os.path.basename(img) in text:
                yield Finding("error", path, 0, "names a bundled image or font", "published", img)


def run_checks(root: str, rev: str | None) -> list[Finding]:
    """Every finding for the plugin folder at root (or at rev)."""
    files, links = files_at_rev(root, rev) if rev else files_on_disk(root)
    out = []
    for check in (
        check_files(files, links),
        check_manifest(files),
        check_frontmatter(files),
        check_images_named(files),
        scan_text(files),
    ):
        out.extend(check)
    if not rev:
        out.extend(check_gitattributes(root, files))
    return out


def main(argv: list[str]) -> int:
    """Command-line entry point."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("plugin_dir", help="the folder that holds .claude-plugin/plugin.json")
    ap.add_argument("--rev", help="read the folder as committed at this git revision")
    ap.add_argument("--strict", action="store_true", help="fail on warnings too")
    ap.add_argument(
        "--github", metavar="PREFIX", help="print GitHub annotations; PREFIX maps paths to the repo"
    )
    ap.add_argument(
        "--quiet-warnings", action="store_true", help="count warnings but don't list them"
    )
    args = ap.parse_args(argv)
    if not os.path.isdir(args.plugin_dir):
        ap.error(f"no such folder: {args.plugin_dir}")
    found = run_checks(args.plugin_dir, args.rev)
    errors = [f for f in found if f.level == "error"]
    warnings = [f for f in found if f.level == "warning"]
    out = sys.stdout
    for f in errors + ([] if args.quiet_warnings else warnings):
        out.write(str(f) + "\n")
        if args.github is not None:
            kind = "error" if f.level == "error" or args.strict else "warning"
            loc = f"file={args.github}{f.path}" + (f",line={f.line}" if f.line else "")
            out.write(
                "::{} {},title={}::{}\n".format(kind, loc, f.rule, f.text[:200].replace("\n", " "))
            )
    out.write(
        f"{len(errors)} error(s), {len(warnings)} warning(s) in {args.plugin_dir}"
        + (f" at {args.rev}" if args.rev else "")
        + "\n"
    )
    failed = errors or (args.strict and warnings)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
