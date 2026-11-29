"""Deterministic component data extraction (plan 4, steps 0-1).

Input: every piece of text known about a part - names from documents, descriptions,
footprints, distributor API attributes. Output: part types and a parameter tree.

Rule of the module: when unsure, leave it out. A parameter that is not matched by a
specific pattern stays unknown; nothing is guessed from part-number prefixes except a
short list of unambiguous manufacturer families.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..text_utils import clean

UNKNOWN = "Unknown"

# ---- part types -------------------------------------------------------------------
# (type, regex on upper-cased description text). Order = priority: specific before generic,
# e.g. ferrite beads quote an impedance in ohms and must not become resistors.
TYPE_RULES: list[tuple[str, str]] = [
    ("ferrite_bead", r"FERRITE|\bBEAD\b"),
    ("oscillator", r"OSCILLATOR|\bTCXO\b|\bVCXO\b|\bXO\b|GENERATOR KWARCOWY"),
    ("crystal", r"CRYSTAL|\bXTAL\b|QUARTZ|KWARC|REZONATOR"),
    ("led", r"\bLED\b|\bDIODA LED\b"),
    ("tvs", r"\bTVS\b|TRANSIENT VOLTAGE|ESD PROTECTION|\bESD\b"),
    ("diode", r"DIODE|DIODA|SCHOTTKY|ZENER|RECTIFIER"),
    ("mosfet", r"MOSFET|\bN-CH\b|\bP-CH\b|\bNCH\b|\bPCH\b"),
    ("transistor", r"TRANSISTOR|\bBJT\b|\bNPN\b|\bPNP\b|\bIGBT\b"),
    ("inductor", r"INDUCTOR|\bCHOKE\b|D[ŁL]AWIK|\bIND\b"),
    ("connector", r"\bCONN\b|CONNECTOR|HEADER|SOCKET|\bJACK\b|\bPLUG\b|RECEPTACLE|TERMINAL BLOCK|\bD SUB\b|Z[ŁL][ĄA]CZ|\bUSB\b.*\b(MINI|MICRO|TYPE|SMD|RA)\b|SD CARD"),
    ("switch", r"SWITCH(?! REGULATOR)|TACTILE|PRZE[ŁL][ĄA]CZNIK|\bSPST\b|\bSPDT\b"),
    ("fuse", r"\bFUSE\b|BEZPIECZNIK|\bPTC\b|POLYFUSE"),
    ("jumper", r"JUMPER|ZWORA|\b0R\b|(?<![\d.,])0 ?OHM"),
    ("mcu", r"\bMCU\b|MICROCONTROLLER|MIKROKONTROLER|CORTEX-M"),
    ("ldo", r"\bLDO\b|LOW DROPOUT|LINEAR REGULATOR"),
    ("dc_dc", r"\bBUCK\b|\bBOOST\b|DC-DC|DC/DC|SWITCHING REGULATOR|STEP-DOWN|STEP-UP"),
    ("voltage_reference", r"\bVREF\b|VOLTAGE REFERENCE|SHUNT REFERENCE"),
    ("current_source", r"CURRENT SOURCE"),
    ("power_switch", r"LOAD SWITCH|POWER SWITCH|\bEFUSE\b|CURRENT[- ]LIMIT|HOT[- ]SWAP|PWR[- ]|IDEAL DIODE|ZASILANIA"),
    ("transceiver", r"TRANSCEIVER|\bCAN\b.*TRANSCEIVER|RS-?485|RS-?232|\bPHY\b"),
    ("rf", r"\bRF\b|\bGNSS\b|\bGPS\b|\bLORA\b|RADIO|\bRCVR\b|ANTENNA|\d+ ?MHZ.*\bDBM\b"),
    ("adc", r"\bADC\b|ANALOG[- ]TO[- ]DIGITAL"),
    ("dac", r"\bDAC\b|DIGITAL[- ]TO[- ]ANALOG"),
    ("opamp", r"OP ?AMP|OPERATIONAL AMPLIFIER|\bAMPLIFIER\b"),
    ("sensor", r"SENSOR|ACCELEROMETER|GYRO|\bIMU\b|INERTIAL|BAROMETRIC|CZUJNIK|MAGNETOMETER"),
    ("interface", r"\bI2C\b|\bI²C\b|\bSPI\b|\bUART\b|BUS EXTENDER|LEVEL SHIFT|ISOLATOR"),
    ("memory", r"EEPROM|FLASH MEMORY|\bSRAM\b|\bFRAM\b|\bNOR\b|\bNAND\b"),
    ("capacitor", r"\bCAP\b|CAPACITOR|KONDENSATOR|\bMLCC\b"),
    ("resistor", r"\bRES\b|RESISTOR|REZYSTOR|\bOHM\b|KOHM|MOHM"),
    ("ic", r"\bIC\b|INTEGRATED CIRCUIT|UK[ŁL]ADY? SCALON"),
]
IC_TYPES = {"mcu", "ldo", "dc_dc", "voltage_reference", "current_source", "power_switch", "transceiver",
            "rf", "adc", "dac", "opamp", "sensor", "interface", "memory"}
DISCRETE_TYPES = {"ferrite_bead", "oscillator", "crystal", "led", "tvs", "diode", "mosfet", "transistor", "inductor",
                  "connector", "switch", "fuse", "jumper"}
ALL_TYPES = [t for t, _ in TYPE_RULES]

# Unambiguous part-number families: (regex, type, manufacturer or "").
PN_FAMILIES: list[tuple[str, str, str]] = [
    (r"^GRM\d", "capacitor", "Murata"),
    (r"^GCM\d", "capacitor", "Murata"),
    (r"^LQW\d", "inductor", "Murata"),
    (r"^LQG\d", "inductor", "Murata"),
    (r"^BLM\d", "ferrite_bead", "Murata"),
    (r"^RC(0201|0402|0603|0805|1206)", "resistor", "Yageo"),
    (r"^CC(0201|0402|0603|0805|1206)", "capacitor", "Yageo"),
    (r"^ERJ-?\d", "resistor", "Panasonic"),
    (r"^CRCW\d", "resistor", "Vishay"),
    (r"^STM32", "mcu", "STMicroelectronics"),
    (r"^ATMEGA|^ATTINY|^ATSAM", "mcu", "Microchip"),
    (r"^ESP32", "mcu", "Espressif"),
    (r"^NRF5\d", "mcu", "Nordic Semiconductor"),
    (r"^LTST-", "led", "Lite-On"),
]

# Resistor/capacitor/... designator prefixes, used only when a clear majority agrees.
DESIGNATOR_TYPES = {"R": "resistor", "C": "capacitor", "L": "inductor", "FB": "ferrite_bead", "D": "diode",
                    "LED": "led", "Q": "transistor", "Y": "crystal", "F": "fuse", "SW": "switch", "JP": "jumper"}

# ---- parameters -----------------------------------------------------------------------
NUM = r"(\d+(?:[.,]\d+)?)"
P_CAP = re.compile(NUM + r"\s*(pF|nF|uF|µF|μF|mF)(?![A-Za-z])", re.I)
P_RES = re.compile(NUM + r"\s*(m|k|K|M|G)?\s*(?:Ω|OHMS?\b|Ohms?\b|ohms?\b)", re.I)
P_RES_SHORT = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)([kKM]|R\d*)(?![\w])")
P_IND = re.compile(NUM + r"\s*(nH|uH|µH|μH|mH)\b", re.I)
P_VOLT = re.compile(r"(?<![\w.])" + NUM + r"\s*(kV|mV|V)(?![\w])")
P_VRANGE = re.compile(NUM + r"\s*(?:to|-|~)\s*" + NUM + r"\s*V\b(?:\s*(Input|Output|Supply))?", re.I)
P_CURR = re.compile(r"(?<![\w.])" + NUM + r"\s*(uA|µA|μA|mA|A)(?![\w])")
P_TOL = re.compile(r"(?:±|\+/-\s*|\+-\s*)\s*" + NUM + r"\s*%|(?<![\w.])" + NUM + r"\s*%")
P_POW = re.compile(r"(?<![\w.])" + NUM + r"\s*(mW|W)(?![\w])")
P_FREQ = re.compile(NUM + r"\s*(Hz|kHz|MHz|GHz)\b", re.I)
P_PPM = re.compile(r"±?\s*" + NUM + r"\s*ppm", re.I)
P_DIEL = re.compile(r"\b(X7R|X5R|X7S|X6S|X8R|X7T|C0G|NP0|COG|Y5V|Z5U)\b", re.I)
P_TEMP = re.compile(r"(-\d+)\s*(?:to|~|\.\.)\s*\+?(\d+)\s*(?:deg\s?C|°C|degC|ºC)", re.I)
P_BITS = re.compile(r"(\d+)\s*-?\s*BIT\b", re.I)
P_POS = re.compile(r"(\d+)\s*(?:POS|-?POSITIONS?|-?PIN)\b", re.I)
P_PITCH = re.compile(NUM + r"\s*MM\b(?=.*(?:HEADER|CONN|PITCH))|PITCH\s*" + NUM + r"\s*MM", re.I)
P_COLOR = re.compile(r"\b(RED|GREEN|BLUE|YELLOW|WHITE|ORANGE|AMBER|RGB|IR|INFRARED|UV)\b", re.I)
P_IFACE = re.compile(r"\b(I2C|I²C|SPI|UART|CAN|RS-?485|RS-?232|USB|SDIO|QSPI|LIN|1-WIRE)\b", re.I)
P_SIZE = re.compile(r"(?<![\w.])(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512)(?![\w.])")
P_PACKAGE = re.compile(
    r"\b(?:(\d{1,3})\s*-?\s*(?:pins?\s+)?)?(SOT-?23(?:-\d)?|SOT-?223|SOT-?89|SOT-?363|SOT-?323|SOD-?\d{3}|SOIC|TSSOP|MSOP|SSOP|"
    r"VQFN|WQFN|UQFN|QFN|DFN|HTQFP|LQFP|TQFP|BGA|LGA|LCC|DIP|TO-?220|TO-?252|TO-?263|DPAK|D2PAK|SMA|SMB|SMC|"
    r"DO-?214\w*|TSOT-?23(?:-\d)?)\s*-?\s*(\d{1,3})?\b", re.I)


def _unit_norm(unit: str) -> str:
    u = unit.replace("µ", "u").replace("μ", "u")
    return {"pf": "pF", "nf": "nF", "uf": "uF", "mf": "mF", "nh": "nH", "uh": "uH", "mh": "mH",
            "ua": "uA", "ma": "mA", "a": "A"}.get(u.lower(), u)


_CAP_SCALE = {"pF": 1.0, "nF": 1e3, "uF": 1e6, "mF": 1e9}


def _capacitance(m: re.Match) -> str:
    unit = _unit_norm(m.group(2))
    pf = float(_num(m.group(1))) * _CAP_SCALE[unit]
    for name, scale in (("mF", 1e9), ("uF", 1e6), ("nF", 1e3), ("pF", 1.0)):
        if pf >= scale or name == "pF":
            v = pf / scale
            return f"{v:.4g}{name}"
    return f"{_num(m.group(1))}{unit}"


def _num(s: str) -> str:
    return s.replace(",", ".")


def _first(pattern: re.Pattern, text: str, fmt) -> str | None:
    m = pattern.search(text)
    return fmt(m) if m else None


def _resistance(text: str, allow_short: bool) -> str | None:
    m = P_RES.search(text)
    if m:
        value, prefix = _num(m.group(1)), (m.group(2) or "")
        prefix = {"K": "k"}.get(prefix, prefix)
        return f"{value}{prefix}Ω"
    if allow_short:
        m = P_RES_SHORT.search(text)
        if m:
            value, suffix = _num(m.group(1)), m.group(2)
            if suffix.upper().startswith("R") and len(suffix) > 1:  # 4R7 style
                return f"{value}.{suffix[1:]}Ω"
            return f"{value}{'' if suffix.upper().startswith('R') else suffix.replace('K', 'k')}Ω"
    return None


def _package(text: str) -> str | None:
    m = P_PACKAGE.search(text)
    if m:
        name = m.group(2).upper().replace("SOT23", "SOT-23").replace("SOT223", "SOT-223")
        pins = m.group(1) or m.group(3)
        if pins and name in ("SOT-23", "TSOT-23") and pins != "3":
            return f"{name}-{pins}"  # "8-pin SOT23" -> SOT-23-8
        return f"{name}-{pins}" if pins and not name[-1].isdigit() else name
    m = P_SIZE.search(text)
    return m.group(1) if m else None


@dataclass
class Evidence:
    """Everything known about one part before classification."""
    names: list[str]                                    # MPN first, then other names
    descriptions: list[str] = field(default_factory=list)
    footprints: list[str] = field(default_factory=list)
    designators: list[str] = field(default_factory=list)
    manufacturer: str = ""
    attributes: dict[str, str] = field(default_factory=dict)   # distributor parameters
    categories: list[str] = field(default_factory=list)        # distributor categories

    def text(self) -> str:
        parts = self.descriptions + self.categories + [f"{k}: {v}" for k, v in self.attributes.items()]
        return " | ".join(clean(p) for p in parts if clean(p))


def is_generic_name(name: str) -> bool:
    """Library placeholders like 'RES-2', 'CAP-NP-2', 'Resistor', 'JUMPER' identify no real part."""
    n = clean(name)
    if len(n) < 3 or not re.search(r"\d", n):
        return True
    if len(n.split()) >= 3:  # a description typed into the name field
        return True
    return bool(re.fullmatch(r"(RES|CAP|IND|LED|DIODE|CONN|JUMPER|FUSE|XTAL|R|C|L|D)[-_ ]?(NP|POL)?[-_ ]?\d{0,2}", n, re.I))


def classify(ev: Evidence) -> list[str]:
    text = ev.text().upper()
    found: list[str] = []
    for t, rx in TYPE_RULES:
        if re.search(rx, text):
            found.append(t)
    name = (ev.names[0] if ev.names else "").upper()
    for rx, t, _ in PN_FAMILIES:
        if re.search(rx, name) and t not in found:
            found.insert(0, t)
    if not found and ev.designators:
        prefixes = [re.match(r"^([A-Z]+)\d+$", d.strip().upper()) for d in ev.designators]
        prefixes = [m.group(1) for m in prefixes if m]
        if prefixes and len(prefixes) >= 0.8 * len(ev.designators):
            common = max(set(prefixes), key=prefixes.count)
            if common in DESIGNATOR_TYPES and prefixes.count(common) >= 0.8 * len(prefixes):
                found.append(DESIGNATOR_TYPES[common])
    # keep the most specific primary type; drop types implied by a stronger one
    if "ferrite_bead" in found:
        found = [t for t in found if t not in ("resistor", "inductor")]
    if {"crystal", "oscillator"} & set(found):
        found = [t for t in found if t != "resistor"]
    if "tvs" in found:
        found = [t for t in found if t != "diode"] + ["diode"]
    if "jumper" in found:
        found = [t for t in found if t not in ("resistor",)]
    if "led" in found:
        found = [t for t in found if t != "diode"]
    if DISCRETE_TYPES & set(found):  # "RF inductor", "SMA connector": not ICs
        found = [t for t in found if t not in IC_TYPES and t != "ic"]
    if IC_TYPES & set(found):
        found = [t for t in found if t not in ("capacitor", "resistor", "ic")] + ["ic"]
    seen: list[str] = []
    for t in found:
        if t not in seen:
            seen.append(t)
    return seen[:4]


def manufacturer_from_name(name: str) -> str:
    for rx, _, mfr in PN_FAMILIES:
        if mfr and re.search(rx, name.upper()):
            return mfr
    return ""


def extract_params(ev: Evidence, types: list[str]) -> dict[str, str]:
    text = ev.text()
    footprint_text = " ".join(ev.footprints)
    primary = types[0] if types else ""
    p: dict[str, str | None] = {}
    if primary == "capacitor":
        p["capacitance"] = _first(P_CAP, text, _capacitance)
        p["voltage_rating"] = _first(P_VOLT, text, lambda m: f"{_num(m.group(1))}{m.group(2)}")
        p["tolerance"] = _first(P_TOL, text, lambda m: f"±{_num(m.group(1) or m.group(2))}%")
        p["dielectric"] = _first(P_DIEL, text, lambda m: m.group(1).upper().replace("COG", "C0G"))
        if re.search(r"ELECTROLYTIC", text, re.I):
            p["technology"] = "aluminium electrolytic"
        elif re.search(r"TANTALUM", text, re.I):
            p["technology"] = "tantalum"
        elif re.search(r"CERAMIC|\bCER\b|MLCC", text, re.I) or p.get("dielectric"):
            p["technology"] = "ceramic (MLCC)"
    elif primary in ("resistor", "jumper"):
        p["resistance"] = "0Ω" if primary == "jumper" else _resistance(text, allow_short=True)
        p["tolerance"] = _first(P_TOL, text, lambda m: f"±{_num(m.group(1) or m.group(2))}%")
        p["power"] = _first(P_POW, text, lambda m: f"{_num(m.group(1))}{m.group(2)}")
    elif primary == "inductor":
        p["inductance"] = _first(P_IND, text, lambda m: f"{_num(m.group(1))}{_unit_norm(m.group(2))}")
        p["current_rating"] = _first(P_CURR, text, lambda m: f"{_num(m.group(1))}{_unit_norm(m.group(2))}")
        p["tolerance"] = _first(P_TOL, text, lambda m: f"±{_num(m.group(1) or m.group(2))}%")
        p["dc_resistance"] = _resistance(text, allow_short=False)
    elif primary == "ferrite_bead":
        p["impedance"] = _first(re.compile(NUM + r"\s*(?:Ω|OHMS?)\s*@\s*" + NUM + r"\s*(MHZ)", re.I), text,
                                lambda m: f"{_num(m.group(1))}Ω @ {_num(m.group(2))}MHz")
        p["current_rating"] = _first(P_CURR, text, lambda m: f"{_num(m.group(1))}{_unit_norm(m.group(2))}")
    elif primary in ("crystal", "oscillator"):
        p["frequency"] = _first(P_FREQ, text, lambda m: f"{_num(m.group(1))}{m.group(2).replace('KHZ', 'kHz').replace('MHZ', 'MHz').replace('khz', 'kHz')}")
        p["load_capacitance"] = _first(P_CAP, text, _capacitance)
        p["frequency_tolerance"] = _first(P_PPM, text, lambda m: f"±{_num(m.group(1))}ppm")
    elif primary == "led":
        p["color"] = _first(P_COLOR, text, lambda m: m.group(1).lower())
    elif primary in ("diode", "tvs"):
        p["voltage"] = _first(P_VOLT, text, lambda m: f"{_num(m.group(1))}{m.group(2)}")
        p["direction"] = ("unidirectional" if re.search(r"UNI-?DIRECTIONAL", text, re.I)
                          else "bidirectional" if re.search(r"BI-?DIRECTIONAL", text, re.I) else None)
    elif primary == "connector":
        p["positions"] = _first(P_POS, text, lambda m: m.group(1))
        p["pitch"] = _first(P_PITCH, text, lambda m: f"{_num(m.group(1) or m.group(2))}mm")
        p["connector_type"] = _first(re.compile(r"\b(SMA|U\.FL|USB|MICRO ?SD|SD CARD|D ?SUB|HEADER|JST|MOLEX|RJ45)\b", re.I),
                                     text, lambda m: m.group(1).upper())
    else:  # ICs and the rest: functional description
        vr = P_VRANGE.findall(text)
        for lo, hi, kind in vr[:2]:
            key = f"{(kind or 'supply').lower()}_voltage"
            p.setdefault(key, f"{_num(lo)}-{_num(hi)}V")
        p["current"] = _first(P_CURR, text, lambda m: f"{_num(m.group(1))}{_unit_norm(m.group(2))}")
        p["resolution"] = _first(P_BITS, text, lambda m: f"{m.group(1)}-bit")
        p["frequency"] = _first(P_FREQ, text, lambda m: f"{_num(m.group(1))}{m.group(2)}")
        ifaces = sorted({m.upper().replace("²", "2") for m in P_IFACE.findall(text)})
        p["interface"] = ", ".join(ifaces) if ifaces else None
    if primary != "connector":  # "SMA" etc. would be read as a diode package
        p["package"] = _package(text) or _package(footprint_text)
    temp = P_TEMP.search(text)
    if temp:
        p["temperature_range"] = f"{temp.group(1)}..+{temp.group(2)}°C"
    return {k: v for k, v in p.items() if v}


# Keys every type should present (unfilled ones become "Unknown").
TEMPLATES: dict[str, list[str]] = {
    "capacitor": ["capacitance", "voltage_rating", "tolerance", "dielectric", "package"],
    "resistor": ["resistance", "tolerance", "power", "package"],
    "jumper": ["resistance", "package"],
    "inductor": ["inductance", "current_rating", "tolerance", "package"],
    "ferrite_bead": ["impedance", "current_rating", "package"],
    "crystal": ["frequency", "load_capacitance", "frequency_tolerance", "package"],
    "oscillator": ["frequency", "frequency_tolerance", "package"],
    "led": ["color", "package"],
    "diode": ["voltage", "package"],
    "tvs": ["voltage", "direction", "package"],
    "connector": ["connector_type", "positions", "pitch"],
    "switch": ["package"],
    "ic": ["function", "package"],
}

ABBREV = {"capacitor": "C", "resistor": "R", "inductor": "L", "ferrite_bead": "FB", "crystal": "Crystal",
          "oscillator": "Osc", "led": "LED", "diode": "D", "tvs": "TVS", "jumper": "Jumper", "mosfet": "MOSFET",
          "transistor": "Q", "connector": "Conn", "switch": "SW", "fuse": "Fuse", "ic": "IC"}
SUMMARY_KEYS = ["capacitance", "resistance", "inductance", "impedance", "frequency", "voltage_rating", "voltage",
                "tolerance", "dielectric", "power", "color", "connector_type", "positions", "interface", "package"]


def template_for(types: list[str]) -> list[str]:
    for t in types:
        if t in TEMPLATES:
            return TEMPLATES[t]
    return ["package"]


def fill_unknown(params: dict, types: list[str]) -> dict:
    out = dict(params)
    for key in template_for(types):
        out.setdefault(key, UNKNOWN)
    return out


def summary_line(types: list[str], params: dict) -> str:
    if not types:
        return ""
    head = ABBREV.get(types[0], types[0].replace("_", " "))
    if types[0] in IC_TYPES:
        head = f"IC, {types[0].replace('_', ' ').replace('dc dc', 'DC-DC').upper() if len(types[0]) <= 4 else types[0].replace('_', ' ')}"
    bits = [str(params[k]) for k in SUMMARY_KEYS if params.get(k) and params[k] != UNKNOWN]
    return ", ".join([head] + bits[:4])
