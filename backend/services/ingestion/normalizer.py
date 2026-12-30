import re
import unicodedata
from typing import Optional, Dict

# 3-Letter ISO Country Code Mapping for National Teams
COUNTRY_ISO_MAP: Dict[str, str] = {
    "Spain": "ESP",
    "Argentina": "ARG",
    "France": "FRA",
    "England": "ENG",
    "Brazil": "BRA",
    "Portugal": "POR",
    "Colombia": "COL",
    "Netherlands": "NED",
    "Germany": "GER",
    "Norway": "NOR",
    "Japan": "JPN",
    "Turkey": "TUR",
    "Türkiye": "TUR",
    "Uruguay": "URU",
    "Switzerland": "SUI",
    "Senegal": "SEN",
    "Mexico": "MEX",
    "USA": "USA",
    "United States": "USA",
    "Canada": "CAN",
    "Morocco": "MAR",
    "Algeria": "ALG",
    "Croatia": "CRO",
    "Ecuador": "ECU",
    "Austria": "AUT",
    "Paraguay": "PAR",
    "South Korea": "KOR",
    "Korea Republic": "KOR",
    "Australia": "AUS",
    "Scotland": "SCO",
    "Iran": "IRN",
    "Uzbekistan": "UZB",
    "Qatar": "QAT",
    "South Africa": "RSA",
    "Haiti": "HAI",
    "Curaçao": "CUW",
    "Cape Verde": "CPV",
    "Panama": "PAN",
    "Ghana": "GHA",
    "New Zealand": "NZL",
    "Jordan": "JOR",
    "Czechia": "CZE",
    "Czech Republic": "CZE",
    "Bosnia and Herzegovina": "BIH",
    "Côte d'Ivoire": "CIV",
    "Ivory Coast": "CIV",
    "Tunisia": "TUN",
    "Poland": "POL",
    "Belgium": "BEL",
    "Egypt": "EGY",
    "Saudi Arabia": "KSA",
    "Iraq": "IRQ",
    "Jamaica": "JAM",
    "Italy": "ITA",
    "Denmark": "DEN",
    "Serbia": "SRB",
    "Ukraine": "UKR",
    "Wales": "WAL",
    "Chile": "CHI",
    "Peru": "PER",
    "Venezuela": "VEN",
    "Bolivia": "BOL",
    "Sweden": "SWE",
    "Greece": "GRE",
    "Romania": "ROU",
    "Hungary": "HUN",
    "Slovakia": "SVK",
    "Slovenia": "SVN",
    "Albania": "ALB",
    "Georgia": "GEO",
    "Ireland": "IRL",
    "Republic of Ireland": "IRL",
    "Northern Ireland": "NIR",
    "Finland": "FIN",
    "Iceland": "ISL",
    "North Macedonia": "MKD",
    "Montenegro": "MNE",
    "Bulgaria": "BUL",
    "Israel": "ISR",
    "Cyprus": "CYP",
    "Luxembourg": "LUX",
    "Armenia": "ARM",
    "Azerbaijan": "AZE",
    "Kazakhstan": "KAZ",
    "Nigeria": "NGA",
    "Cameroon": "CMR",
    "Mali": "MLI",
    "DR Congo": "COD",
    "Congo DR": "COD",
    "Burkina Faso": "BFA",
    "Guinea": "GUI",
    "Zambia": "ZAM",
    "Angola": "ANG",
    "Costa Rica": "CRC",
    "Honduras": "HON",
    "El Salvador": "SLV",
    "Trinidad and Tobago": "TRI",
    "Guatemala": "GUA",
    "United Arab Emirates": "UAE",
    "UAE": "UAE",
    "China": "CHN",
    "India": "IND",
    "Oman": "OMA",
    "Bahrain": "BHR",
    "Thailand": "THA",
    "Vietnam": "VIE",
    "Indonesia": "IDN",
}

# National-team spelling variants plus club names used in the UEFA draw JSON
# that differ from API-Football / ClubElo canonical names.
TEAM_NAME_ALIASES = {
    "Korea Republic": "South Korea",
    "Czech Republic": "Czechia",
    "Bosnia & Herzegovina": "Bosnia and Herzegovina",
    "Bosnia & Herzegov.": "Bosnia and Herzegovina",
    "Bosnia & Herz.": "Bosnia and Herzegovina",
    "Cote d'Ivoire": "Côte d'Ivoire",
    "Ivory Coast": "Côte d'Ivoire",
    "Curacao": "Curaçao",
    "United States": "USA",
    "Club Brugge": "Club Brugge KV",
    "Bayern Munich": "Bayern München",
    "Paris Saint-Germain": "Paris Saint Germain",
    "Atletico Madrid": "Atlético Madrid",
    "Atletico de Madrid": "Atlético Madrid",
    "Atlético de Madrid": "Atlético Madrid",
    "Club Atlético de Madrid": "Atlético Madrid",
    "Bodo/Glimt": "Bodø/Glimt",
    "ŠK Slovan Bratislava": "Slovan Bratislava",
    "SK Slovan Bratislava": "Slovan Bratislava",
    "Inter Milan": "Inter",
    "Young Boys": "BSC Young Boys",
    "FC Salzburg": "Red Bull Salzburg",
    "Crvena Zvezda": "FK Crvena Zvezda",
    "Red Star Belgrade": "FK Crvena Zvezda",
    "Sparta Prague": "Sparta Praha",
    "Brest": "Stade Brestois 29",
    "Como 1907": "Como",
    "Man United": "Manchester United",
    "Manchester United FC": "Manchester United",
    "PSV": "PSV Eindhoven",
    "Bayern": "Bayern München",
    "Shaktar": "Shakhtar Donetsk",
    "Shakhtar": "Shakhtar Donetsk",
    "Atleti": "Atlético Madrid",
    "Porto": "FC Porto",
    "Braga": "SC Braga",
    "Arsenal FC": "Arsenal",
    # Football-Data.org La Liga spellings → catalog clubs used by historic rows.
    "Barça": "Barcelona",
    "Málaga CF": "Malaga",
    "Deportivo Alavés": "Alaves",
    "RC Celta de Vigo": "Celta Vigo",
    "RC Deportivo La Coruña": "Deportivo La Coruna",
    "Real Racing Club de Santander": "Racing Santander",
    # Approved pairs of data/team_merge_review.json. A test keeps the two in step.
    "Man City": "Manchester City",
    "PSG": "Paris Saint Germain",
    "Dortmund": "Borussia Dortmund",
    "Stuttgart": "VfB Stuttgart",
    "RC Lens": "Lens",
    "Slavia Prague": "Slavia Praha",
    "AEK Athens": "PAE AEK",
    "Sabah": "Sabah FK",
    "Sl. Bratislava": "Slovan Bratislava",
    "Besiktas": "Beşiktaş",
    "Celta de Vigo": "Celta Vigo",
    "Ferencvarosi TC": "Ferencvárosi TC",
    "KI Klaksvik": "KÍ Klaksvík",
    "Lillestrom": "Lillestrøm",
    "OFI": "OFI Crete",
    "Qarabag": "Qarabağ FK",
    "RB Salzburg": "Red Bull Salzburg",
    "Union Saint-Gilloise": "Union St. Gilloise",
    "Vikingur Reykjavik": "Víkingur Reykjavík",
    "Heart of Midlothian": "Heart Of Midlothian",
    "Aarhus": "Aarhus GF",
    "Artsakh": "FC Noah",
    "Austria Vienna": "Austria Wien",
    "İstanbul Başakşehir": "Başakşehir",
    "FC Iberia 1999": "Saburtalo",
    "HB": "HB Torshavn",
    "IFK Goteborg": "IFK Göteborg",
    "Kalju Nomme": "Kalju Nõmme",
    "Ludogorets": "Ludogorets Razgrad",
    "Mjallby AIF": "Mjällby AIF",
    "Rapid Vienna": "Rapid Wien",
    "Shkendija": "Shkëndija Tetovo",
    "Tromso": "Tromsø IL",
    "Valur Reykjavik": "Valur Reykjavík",
    "FC Levadia": "FC Levadia Tallinn",
    "Estrela da Amadora": "Estrela",
    "Vitória SC": "Guimaraes",
    "Leixoes": "Leixões SC",
    "Louletano": "Louletano DC",
    "Sutton Utd": "Sutton United",
    "Kosovo National Team": "Kosovo",
    "FYR Macedonia": "North Macedonia",
    "Rep. Of Ireland": "Republic of Ireland",
    "Turkey": "Türkiye",
    # Highlightly spellings.
    "Lommel SK": "Lommel United",
    "Waasland-Beveren": "SK Beveren",
    # openfootball spellings, paired with the stored club by match calendar (2025/26 and 2026/27).
    "AFC Bournemouth": "Bournemouth",
    "Brighton & Hove Albion FC": "Brighton",
    "Coventry City FC": "Coventry",
    "Ipswich Town FC": "Ipswich",
    "Leeds United FC": "Leeds",
    "Newcastle United FC": "Newcastle",
    "Tottenham Hotspur FC": "Tottenham",
    "West Ham United FC": "West Ham",
    "Wolverhampton Wanderers FC": "Wolves",
    "1. FC Union Berlin": "Union Berlin",
    "1. FSV Mainz 05": "FSV Mainz 05",
    "Bayer 04 Leverkusen": "Bayer Leverkusen",
    "SV 07 Elversberg": "SV Elversberg",
    "SV Werder Bremen": "Werder Bremen",
    "TSG 1899 Hoffenheim": "1899 Hoffenheim",
    "CA Osasuna": "Osasuna",
    "Levante UD": "Levante",
    "RCD Espanyol de Barcelona": "Espanyol",
    "RCD Mallorca": "Mallorca",
    "Rayo Vallecano de Madrid": "Rayo Vallecano",
    "Real Betis Balompié": "Real Betis",
    "Real Oviedo": "Oviedo",
    "Real Oviedo CF": "Oviedo",
    "Real Sociedad de Fútbol": "Real Sociedad",
    "ACF Fiorentina": "Fiorentina",
    "Atalanta BC": "Atalanta",
    "Cagliari Calcio": "Cagliari",
    "FC Internazionale Milano": "Inter",
    "Frosinone Calcio": "Frosinone",
    "Genoa CFC": "Genoa",
    "Parma Calcio 1913": "Parma",
    "SS Lazio": "Lazio",
    "SSC Napoli": "Napoli",
    "US Sassuolo Calcio": "Sassuolo",
    "Udinese Calcio": "Udinese",
    "AJ Auxerre": "Auxerre",
    "Angers SCO": "Angers",
    "ES Troyes AC": "Estac Troyes",
    "Le Havre AC": "Le Havre",
    "Lille OSC": "Lille",
    "OGC Nice": "Nice",
    "Olympique Lyonnais": "Lyon",
    "Olympique de Marseille": "Marseille",
    "RC Strasbourg Alsace": "Strasbourg",
    "Racing Club de Lens": "Lens",
    "Stade Rennais FC 1901": "Rennes",
    "AFC Ajax": "Ajax",
    "AZ": "AZ Alkmaar",
    "FC Twente '65": "Twente",
    "Feyenoord Rotterdam": "Feyenoord",
    "NEC": "NEC Nijmegen",
    "SBV Excelsior": "Excelsior",
    "SC Cambuur-Leeuwarden": "Cambuur",
    "Willem II Tilburg": "Willem II",
    "Académico de Viseu FC": "Academico Viseu",
    "CD Nacional": "Nacional",
    "CD Santa Clara": "Santa Clara",
    "CF Estrela da Amadora": "Estrela",
    "CS Marítimo": "Maritimo",
    "Casa Pia AC": "Casa Pia",
    "FC Famalicão": "Famalicao",
    "GD Estoril Praia": "Estoril",
    "Sport Lisboa e Benfica": "Benfica",
    "Sporting Clube de Braga": "SC Braga",
    "Sporting Clube de Portugal": "Sporting CP",
    "Vitória Guimarães": "Guimaraes",
    "Botafogo FR": "Botafogo",
    "CA Mineiro": "Atletico-MG",
    "CA Paranaense": "Atletico Paranaense",
    "CR Flamengo": "Flamengo",
    "CR Vasco da Gama": "Vasco DA Gama",
    "Chapecoense AF": "Chapecoense-sc",
    "Clube do Remo": "Remo",
    "Coritiba FBC": "Coritiba",
    "Cruzeiro EC": "Cruzeiro",
    "EC Bahia": "Bahia",
    "EC Vitória": "Vitoria",
    "Grêmio FBPA": "Gremio",
    "SC Corinthians Paulista": "Corinthians",
    "SE Palmeiras": "Palmeiras",
    "São Paulo FC": "Sao Paulo",
}

# Former or alternative names, as folded by ``fold_name``.
_SAME_CLUB = {
    "waasland beveren": "sk beveren",
    "lommel sk": "lommel united",
    "wolverhampton": "wolves",
    "wolverhampton wanderers": "wolves",
}

# Letters that Unicode decomposition does not split into a base letter and an accent.
_LETTERS = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "ı": "i", "ß": "ss", "æ": "ae", "œ": "oe"})


def fold_name(name: str) -> str:
    """Lowercase words without accents or punctuation."""
    text = unicodedata.normalize("NFKD", name.lower().translate(_LETTERS))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    words = "".join(ch if ch.isalnum() else " " for ch in text).split()
    text = " ".join("st" if word == "saint" else word for word in words)
    return _SAME_CLUB.get(text, text)


class NameNormalizer:
    """
    Provides team name normalization, ISO country code mapping, and fuzzy name matching.
    Implemented as a module singleton so all callers share the same cached instance.
    """
    _instance = None

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(NameNormalizer, cls).__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self, iso_map: Optional[Dict[str, str]] = None):
        if getattr(self, "_initialized", False):
            return
        self.iso_map = iso_map if iso_map is not None else COUNTRY_ISO_MAP
        self._initialized = True

    def get_country_code(self, team_name: str) -> Optional[str]:
        """
        Returns the 3-letter ISO country code for a national team, or None if not found.
        """
        if not team_name:
            return None
        cleaned = self.normalize(team_name)
        return self.iso_map.get(cleaned) or self.iso_map.get(team_name.strip())

    def normalize(self, name: str) -> str:
        """
        Standardizes team name by stripping whitespace and mapping known alias variants.
        """
        if not name:
            return ""
        name = name.strip()
        return TEAM_NAME_ALIASES.get(name, name)

    def lookup_key(self, name: str) -> str:
        """Comparable club key: aliases, trailing years, and FC/SC prefixes stripped.

        A hyphen reads as a space, so "Paris Saint-Germain FC" and
        "Paris Saint Germain" share a key.
        """
        n = self.normalize(name)
        n = re.sub(r"\s+\d{4}$", "", n).strip().lower().replace("-", " ")
        for prefix in ("fc ", "sc ", "ac ", "as ", "fk ", "sk ", "rb ", "rc ", "us "):
            if n.startswith(prefix):
                n = n[len(prefix):]
                break
        for suffix in (" fc", " cf", " sc", " afc", " kv"):
            if n.endswith(suffix):
                n = n[: -len(suffix)]
                break
        return " ".join(n.split())

    def match_names(self, db_name: str, api_name: str) -> bool:
        """
        Compares two team names for equivalence. Aliases, accents, punctuation and
        affixes such as FC are ignored, and one name may be part of the other. Only
        whole words count: "Inter" is part of "Inter Miami", not of "Internacional".
        """
        if not db_name or not api_name:
            return False

        key1, key2 = fold_name(self.lookup_key(db_name)), fold_name(self.lookup_key(api_name))
        if key1 and key1 == key2:
            return True

        words1, words2 = fold_name(self.normalize(db_name)), fold_name(self.normalize(api_name))
        if not words1 or not words2:
            return False
        return f" {words1} " in f" {words2} " or f" {words2} " in f" {words1} "


default_normalizer = NameNormalizer()

