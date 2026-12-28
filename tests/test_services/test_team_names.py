from backend.services.ingestion import NameNormalizer

def test_normalize_aliases():
    norm = NameNormalizer()
    assert norm.normalize("Czech Republic") == "Czechia"
    assert norm.normalize("Korea Republic") == "South Korea"
    assert norm.normalize("Ivory Coast") == "Côte d'Ivoire"
    assert norm.normalize("Cote d'Ivoire") == "Côte d'Ivoire"
    assert norm.normalize("United States") == "USA"
    assert norm.normalize("Bosnia & Herzegovina") == "Bosnia and Herzegovina"
    assert norm.normalize("Curacao") == "Curaçao"
    assert norm.normalize("Como 1907") == "Como"
    assert norm.normalize("Man United") == "Manchester United"
    assert norm.normalize("PSV") == "PSV Eindhoven"
    assert norm.lookup_key("Como 1907") == "como"
    assert norm.lookup_key("FC Porto") == "porto"
    assert norm.lookup_key("Porto") == "porto"


def test_lookup_key_reads_a_hyphen_as_a_space():
    norm = NameNormalizer()
    assert norm.lookup_key("Paris Saint-Germain FC") == "paris saint germain"
    assert norm.lookup_key("Paris Saint Germain") == "paris saint germain"
    assert norm.lookup_key("Paris FC") == "paris"


def test_get_country_code():
    norm = NameNormalizer()
    assert norm.get_country_code("Spain") == "ESP"
    assert norm.get_country_code("Czech Republic") == "CZE"
    assert norm.get_country_code("Ivory Coast") == "CIV"
    assert norm.get_country_code("NonExistentCountry") is None

def test_match_names():
    norm = NameNormalizer()
    # Exact and alias matches
    assert norm.match_names("Czech Republic", "Czechia") is True
    assert norm.match_names("Ivory Coast", "Côte d'Ivoire") is True
    
    # Substring / partial matches
    assert norm.match_names("Arsenal", "Arsenal FC") is True
    assert norm.match_names("Chelsea FC", "Chelsea") is True
    
    # Special team aliases
    assert norm.match_names("Wolves", "Wolverhampton Wanderers") is True
    assert norm.match_names("Wolverhampton", "Wolves") is True
    assert norm.match_names("Nottingham Forest", "Forest") is True
    
    # Negative matches
    assert norm.match_names("Arsenal", "Chelsea") is False
    assert norm.match_names("", "Spain") is False
    assert norm.match_names("Atlético Madrid", "Atlético de Madrid") is True
    assert norm.match_names("Slovan Bratislava", "ŠK Slovan Bratislava") is True
