import re
import unicodedata

# ---------------------------------------------------------------------------
# Complaint categories and their keywords.
#
# Each category has English, Tamil and Tanglish (Tamil typed in English
# letters) keywords.
#
# How matching works:
# * English / Tanglish keywords match whole words. A plural "s" / "es" is
#   accepted automatically, so "hospital" also matches "hospitals".
# * Tamil keywords match anywhere in the text. That is why many Tamil
#   keywords are word STEMS: "மருத்துவ" matches மருத்துவமனை, மருத்துவர்,
#   மருத்துவமனையில் and so on. (Tamil joins suffixes onto words, so a full
#   word would miss most forms.)
# * Every matching keyword adds its length to the category's score, so a
#   longer, more specific phrase wins over a short generic word.
#
# The order here is the order shown in the Category dropdown. Existing
# category names are unchanged, so old complaints keep their category.
# "Other" must stay last.
# ---------------------------------------------------------------------------

COMPLAINT_CATEGORIES = {
    "Water Supply": [
        "water is not coming", "water not coming", "no water supply", "no water",
        "water shortage", "water supply", "drinking water", "no drinking water",
        "water problem", "borewell", "water tank", "water motor",
        "thanni varala", "thanni illa", "thanneer varala", "thanni prachanai",
        "kudineer",
        "குடிநீர்", "தண்ணீர் வர", "தண்ணீர் இல்ல", "தண்ணி வர", "தண்ணி இல்ல",
        "தண்ணீர் பிரச்", "தண்ணீர் தட்டுப்பாடு", "ஆழ்துளை", "குடிதண்ணீர்",
        "water", "thanni", "thanneer", "thanni prachanai",
        "தண்ணி",
    ],
    "Water Leakage": [
        "water is leaking", "pipe is leaking", "pipe is broken", "broken pipe",
        "water leakage", "water leak", "leaking pipe", "pipe burst", "tap leaking",
        "pipe udanju", "pipe odanju",
        "தண்ணீர் கசி", "குழாய் உடை", "குழாயில் கசி", "பைப் உடை", "கசிவு",
        "தண்ணி கசி", "பைப் கசி", "குழாய் கசி",
    ],
    "Drainage": [
        "drainage", "drain", "sewage", "blocked drain", "drain overflow",
        "dirty water", "manhole overflow",
        "saakadai", "sakkadai", "saakkadai",
        "சாக்கடை", "கழிவுநீர்", "கழிவு நீர்", "கால்வாய் அடைப்பு", "வடிகால்",
    ],
    "Garbage": [
        "garbage", "trash", "rubbish", "waste", "dustbin", "litter",
        "garbage not collected", "waste not collected",
        "kuppai",
        "குப்பை", "குப்பை அள்ள", "குப்பை அகற்ற", "குப்பைத் தொட்டி",
    ],
    "Road Damage": [
        "pothole", "road is damaged", "road is broken", "road is very bad",
        "damaged road", "broken road", "road damage", "road repair", "road",
        "road sari illa", "pallam",
        "சாலை", "ரோடு", "சாலை சேதம", "சாலையில் பள்ளம", "சாலை பழுது",
        "பள்ளம", "குண்டும் குழியும",
    ],
    "Street Light": [
        "street light", "streetlight", "street lamp", "road light",
        "light is not working", "lights are not working", "light is not burning",
        "light not working", "lamp not working",
        "light eriyala", "light eriyavillai", "theru vilakku",
        "தெருவிளக்கு", "தெரு விளக்கு", "விளக்கு எரிய", "லைட் எரிய",
    ],
    "Electricity": [
        "no power", "power cut", "no electricity", "electricity problem",
        "power outage", "broken electric wire", "voltage", "voltage fluctuation",
        "transformer", "current cut", "eb office", "electric pole",
        "current illa", "current illai", "current poiduchu",
        "மின்தடை", "மின்வெட்டு", "மின்சார", "கரண்ட்", "மின்கம்ப", "டிரான்ஸ்பார்மர்",
    ],
    "Health & Hospital": [
        "hospital", "doctor", "nurse", "medicine", "medical", "clinic",
        "phc", "primary health centre", "primary health center", "health centre",
        "health center", "ambulance", "dispensary", "no doctor",
        "hospital not working", "maternity",
        "aaspathiri", "aspathri", "maruthuvamanai", "marunthu", "marundhu",
        "doctor illa",
        "மருத்துவ", "ஆஸ்பத்திரி", "ஆஸ்பத்ரி", "டாக்டர்", "மருந்து",
        "சிகிச்சை", "ஆம்புலன்ஸ்", "செவிலிய", "சுகாதார நிலைய", "ஆரம்ப சுகாதார",
        "பிரசவ",
    ],
    "Education & Schools": [
        "school", "teacher", "college", "classroom", "student",
        "anganwadi", "midday meal", "noon meal", "school building",
        "palli", "vaathiyar", "vathiyar",
        "பள்ளி", "ஆசிரியர்", "மாணவ", "அங்கன்வாடி", "சத்துணவு", "கல்லூரி",
        "வகுப்பறை",
    ],
    "Public Transport": [
        "bus", "bus stop", "bus stand", "bus not coming", "no bus",
        "college bus", "school bus", "bus service", "bus timing",
        "bus varala", "bus illa",
        "பஸ்", "பேருந்து", "பேருந்து நிறுத்த", "பஸ் வர", "பஸ் ஸ்டாண்ட்",
    ],
    "Ration Shop": [
        "ration", "ration shop", "ration card", "pds", "fair price shop",
        "ration rice", "ration kadai",
        "ரேஷன்", "ரேசன்", "நியாய விலை", "குடும்ப அட்டை", "ரேஷன் அரிசி",
    ],
    "Flooding & Water Logging": [
        "flood", "flooding", "water logging", "waterlogging", "water stagnation",
        "stagnant water", "rain water", "rainwater", "inundated", "water entered",
        "mazhai thanni", "thanni thengi",
        "வெள்ளம்", "வெள்ளத்", "வெள்ளப்", "மழைநீர்", "மழை நீர்", "தண்ணீர் தேங்", "நீர் தேங்", "தேங்கி",
        "தண்ணி தேங்", "மழை தண்ணி",
    ],
    "Public Safety": [
        "unsafe", "dangerous area", "open manhole", "fallen tree", "exposed wire",
        "accident risk", "dangerous", "traffic signal", "speed breaker",
        "திறந்த சாக்கடை மூடி", "ஆபத்தான", "அபாயகரமான மின்கம்பி", "விபத்து",
    ],
    "Public Toilets": [
        "public toilet", "toilet not clean", "toilet problem", "dirty toilet", "toilet is dirty", "toilet is not clean", "toilet",
        "பொது கழிப்பிட", "கழிப்பறை", "கழிப்பிட",
    ],
    "Stray Animals": [
        "stray dog", "street dog", "stray cattle", "stray animal", "dog", "cattle",
        "cow", "pig", "dog bite",
        "naai thollai", "naai",
        "நாய்", "தெருநாய்", "தெரு மாடு", "மாடுகள்", "பன்றி",
    ],
    "Wild Animals": [
        "elephant", "wild elephant", "wild boar", "leopard", "wild animal",
        "monkey", "snake", "bison", "crop damage by animals",
        "yaanai", "yanai", "kurangu", "paambu", "kaattu panni",
        "யானை", "காட்டு யானை", "காட்டுப்பன்றி", "காட்டுப் பன்றி", "சிறுத்தை",
        "குரங்கு", "பாம்பு", "காட்டெருமை",
    ],
    "Agriculture & Irrigation": [
        "crop", "farmer", "farming", "agriculture", "irrigation", "canal",
        "lake", "tank bund", "fertilizer", "paddy", "seeds",
        "vivasayam", "payir", "eri", "vaaikkal",
        "விவசாய", "பயிர்", "ஏரியில்", "ஏரிக்கரை", "ஏரி நீர்", "வாய்க்கால்", "உரம்", "நெல் பயிர்", "நெல் கொள்முதல்", "பாசன",
    ],
    "Govt Office & Certificates": [
        "certificate", "community certificate", "income certificate",
        "birth certificate", "death certificate", "patta", "chitta", "vao",
        "taluk", "tahsildar", "pension", "bribe", "government office",
        "village office", "e-sevai", "esevai", "aadhaar",
        "lanjam", "pension varala",
        "சான்றிதழ்", "பட்டா மாற்ற", "பட்டா வாங்க", "பட்டா கிடைக்க", "பட்டா வழங்க", "சிட்டா", "தாலுகா", "வட்டாட்சியர்",
        "கிராம நிர்வாக அலுவலர்", "ஓய்வூதிய", "லஞ்ச", "அரசு அலுவலக", "இ-சேவை",
    ],
    "Encroachment": [
        "encroachment", "encroached", "illegal construction", "footpath blocked",
        "land grabbing",
        "aakramippu",
        "ஆக்கிரமிப்பு", "ஆக்கிரமி", "சட்டவிரோத கட்டட",
    ],
    "Pollution & Noise": [
        "pollution", "smoke", "air pollution", "noise", "loudspeaker",
        "loud music", "bad smell", "burning waste", "factory waste",
        "pugai", "satham",
        "மாசு", "புகையால்", "புகை வர", "புகை மூட்ட", "சத்தம்", "துர்நாற்றம", "நாற்றம", "ஒலிபெருக்கி",
    ],
    "Mobile Network": [
        "no signal", "mobile signal", "phone signal", "network", "mobile network", "mobile tower", "cell tower",
        "internet", "no network",
        "signal illa", "range illa", "network illa",
        "சிக்னல் இல்ல", "சிக்னல் கிடைக்க", "செல்போன் சிக்னல்", "நெட்வொர்க்", "மொபைல் டவர்", "செல் டவர்",
    ],
    "Parks & Trees": [
        "park", "playground", "tree cutting", "trees cut", "garden",
        "பூங்கா", "விளையாட்டு மைதான", "மரம் வெட்ட", "மரங்கள் வெட்ட",
    ],
    "Mosquitoes and Pests": [
        "mosquito", "mosquito breeding", "pest problem", "insect problem",
        "dengue", "malaria", "rats", "rat problem",
        "kosu thollai", "kosu",
        "கொசு", "டெங்கு", "எலி தொல்லை",
    ],
    "Other": [],
}


def normalize_text(text):
    """Normalize English and Tamil complaint text."""
    text = unicodedata.normalize("NFC", text)
    text = text.lower().strip()
    text = re.sub(r"\s+", " ", text)
    return text


# Pre-compiled patterns: (category, keyword, regex or None for Tamil substring).
_PATTERNS = []
for _category, _keywords in COMPLAINT_CATEGORIES.items():
    for _keyword in dict.fromkeys(_keywords):  # drop duplicates, keep order
        _kw = normalize_text(_keyword)
        if _kw.isascii():
            # Whole words only; an optional plural "s" / "es" is allowed.
            _regex = re.compile(r"(?<!\w)" + re.escape(_kw) + r"(?:s|es)?(?!\w)")
        else:
            _regex = None
        _PATTERNS.append((_category, _kw, _regex))


def keyword_matches(text, keyword):
    """Match English whole words (plurals allowed) and Tamil phrases/stems."""
    keyword = normalize_text(keyword)
    if keyword.isascii():
        pattern = r"(?<!\w)" + re.escape(keyword) + r"(?:s|es)?(?!\w)"
        return bool(re.search(pattern, text))
    return keyword in text


def classify_complaint(complaint_text):
    """
    Classify a civic complaint into one of COMPLAINT_CATEGORIES.
    Works with English, Tamil and Tanglish text. Returns "Other" only when
    no keyword of any category is found.
    """
    if not isinstance(complaint_text, str):
        return "Other"

    text = normalize_text(complaint_text)
    if not text:
        return "Other"

    scores = {}
    for category, keyword, regex in _PATTERNS:
        found = regex.search(text) if regex is not None else (keyword in text)
        if found:
            # Longer, more specific phrases receive more weight.
            scores[category] = scores.get(category, 0) + len(keyword)

    if not scores:
        return "Other"

    # Highest keyword score wins; on a tie, the category listed first wins.
    return max(scores, key=scores.get)


if __name__ == "__main__":

    test_complaints = [
        ("Garbage is not collected in our village", "Garbage"),
        ("The drainage is blocked", "Drainage"),
        ("There is no drinking water", "Water Supply"),
        ("Water is leaking from the pipe", "Water Leakage"),
        ("There is a pothole on our road", "Road Damage"),
        ("The street light is not working", "Street Light"),
        ("There is a power cut in our area", "Electricity"),
        ("There is a voltage fluctuation in our home", "Electricity"),
        ("There is an open manhole near the school", "Public Safety"),
        ("The public toilet is very dirty", "Public Toilets"),
        ("Stray dogs are creating problems", "Stray Animals"),
        ("There are too many mosquitoes", "Mosquitoes and Pests"),
        ("My college bus is late", "Public Transport"),
        ("No doctor in the government hospital", "Health & Hospital"),
        ("Teachers are not coming to the school", "Education & Schools"),
        ("Ration shop is closed for a week", "Ration Shop"),
        ("Elephants are damaging our crops", "Wild Animals"),
        ("Rain water is stagnant on our street", "Flooding & Water Logging"),
        ("VAO is asking bribe for patta", "Govt Office & Certificates"),
        ("No mobile signal in our village", "Mobile Network"),
        ("எங்கள் பகுதியில் குப்பைகள் அகற்றப்படவில்லை", "Garbage"),
        ("குடிநீர் வரவில்லை", "Water Supply"),
        ("சாலையில் பள்ளம் உள்ளது", "Road Damage"),
        ("மருத்துவமனை தினமும் இயங்குவதில்லை", "Health & Hospital"),
        ("ஆஸ்பத்திரியில் டாக்டர் இல்லை", "Health & Hospital"),
        ("பள்ளியில் ஆசிரியர் வரவில்லை", "Education & Schools"),
        ("ரேஷன் கடையில் அரிசி இல்லை", "Ration Shop"),
        ("காட்டு யானை வயலுக்குள் வருகிறது", "Wild Animals"),
        ("மழைநீர் தெருவில் தேங்கி நிற்கிறது", "Flooding & Water Logging"),
        ("பட்டா வாங்க லஞ்சம் கேட்கிறார்கள்", "Govt Office & Certificates"),
        ("சாக்கடை தண்ணீர் வீட்டுக்குள் வருகிறது", "Drainage"),
        ("பஸ் சரியான நேரத்துக்கு வருவதில்லை", "Public Transport"),
        ("thanni varala romba naala", "Water Supply"),
        ("light eriyala theru la", "Street Light"),
        ("hospital la doctor illa", "Health & Hospital"),
        ("எங்க தெருவுல தண்ணி ரொம்ப பிரச்சினையா இருக்கு", "Water Supply"),
    ]

    passed = 0
    for complaint, expected in test_complaints:
        category = classify_complaint(complaint)
        ok = category == expected
        passed += ok
        print(f"{'OK ' if ok else 'BAD'} {category:<28} <- {complaint}" + ("" if ok else f"   (expected {expected})"))
    print("-" * 60)
    print(f"{passed}/{len(test_complaints)} correct")
