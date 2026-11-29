from pathlib import Path

from conftest import EXAMPLES

from src.components import extract
from src.documents.parsers.bom_parser import grid_to_rows, parse_bom
from src.documents.parsers.purchase_parser import _rows_from_tables, parse_purchase
from src.scanner.decode import decode_image, parse_ecia, useful

BOMS = EXAMPLES / "BOMs examples"


def test_bom_xlsx_and_xml_agree():
    a = parse_bom(BOMS / "bom1.xlsx")
    b = parse_bom(BOMS / "bom3.xml")
    assert len(a.rows) == len(b.rows) == 55
    first = a.rows[0]
    assert first.part_number == "LTST-C191GKT"
    assert first.reference_designators == "3V3, 5V"
    assert first.quantity == 2
    assert first.extra["Footprint"] == "FP-LTST-C191GKT-MFG"
    assert [r.part_number for r in a.rows] == [r.part_number for r in b.rows]


def test_bom_csv_with_preamble_and_synonyms(tmp_path: Path):
    p = tmp_path / "x.csv"
    p.write_text("Project X BOM\n\nQty;Mfr Part Number;Ref Des;Supplier;Supplier Part Number;Unit Price\n"
                 "4;RC0603FR-0710KL;R1,R2,R3,R4;Mouser;603-RC0603FR-0710KL;0,05\n;;;;;\n", encoding="utf-8")
    rows = parse_bom(p).rows
    assert len(rows) == 1
    r = rows[0]
    assert (r.quantity, r.manufacturer_part, r.supplier, r.supplier_part, r.price) == (
        4, "RC0603FR-0710KL", "Mouser", "603-RC0603FR-0710KL", "0,05")


def test_bom_without_header_fails():
    import pytest

    with pytest.raises(ValueError):
        grid_to_rows([["a", "b"], ["1", "2"]])


def test_purchase_btc_invoice():
    d = parse_purchase(EXAMPLES / "Purchase lists" / "Faktura1.pdf")
    assert d.meta["invoice_number"] == "F/2026/89545"
    assert d.meta["document_date"] == "17.11.2026"
    assert d.meta["sender"].startswith("BTC Korporacja")
    assert "AKADEMIA" in d.meta["receiver"]
    assert [(r.part_number, r.supplier_part, r.quantity) for r in d.rows] == [
        ("POEA2FB1V13W1X12", "1210457", 1), ("LT3092ETS8#TRPBF", "1210458", 1),
        ("LTC4421HUHE#PBF", "1210459", 1), ("ASM330LHHXTR", "1210455", 1)]
    assert d.rows[0].price == "50,00"
    assert d.suggested_tags == {"purchase": ["F/2026/89545"]}


def test_purchase_mouser_style_table():
    # Shape of a Mouser pro-forma (docs/research/Purchase lists/faktura2.png) as pdfplumber returns it.
    header = ["Nr\npozycji\nLine No.", "Nr katalogowy Mouser\nNr katalogowy u producenta\nOpis",
              "Zamówiona\nilość\nQuantity\nOrdered", "Wysłana ilość\nQuantity\nShipped",
              "Cena jednostkowa\nUnit Price(PLN)", "Wartość towaru\nExtended\nPrice(PLN)"]
    row = ["1", "538-73251-2120\nNumer katalogowy u producenta: 73251-2120\nMolex SMA JACK 50 OHM EDGE / Złącza RF\n"
           "TARIC:8536691000 COO:TW ACO:-- COD:--", "3", "", "16,38", "49,14"]
    rows = _rows_from_tables([[header, row]], "Mouser Electronics")
    assert len(rows) == 1
    r = rows[0]
    assert r.part_number == "73251-2120"
    assert r.manufacturer_part == "73251-2120"
    assert r.supplier_part == "538-73251-2120"
    assert r.quantity == 3 and r.price == "16,38"
    assert "TARIC" not in r.description and "Molex" in r.description


def test_extract_examples():
    def summary(name, desc, des=""):
        ev = extract.Evidence(names=[name], descriptions=[desc], designators=des.split(",") if des else [])
        t = extract.classify(ev)
        return t, extract.extract_params(ev, t)

    t, p = summary("RC0603FR-1310KL", "Chip Resistor, 10 KOhm, +/- 1%, 0.1 W, -55 to 155 degC, 0603 (1608 Metric)")
    assert t[0] == "resistor" and p["resistance"] == "10kΩ" and p["tolerance"] == "±1%" and p["package"] == "0603"
    t, p = summary("CC0603KRX7R9BB103", "CAP CER 10000PF 50V X7R 0603")
    assert t[0] == "capacitor" and p["capacitance"] == "10nF" and p["voltage_rating"] == "50V" and p["dielectric"] == "X7R"
    t, p = summary("BLM18PG121SN1D", "Chip Ferrite Bead, 0603, 120Ω @ 100MHz, 0.05Ω, 25%, 2A")
    assert t == ["ferrite_bead"] and p["impedance"] == "120Ω @ 100MHz"
    t, _ = summary("73251-2120", "CONN SMA JACK STR 50OHM EDGE MNT")
    assert t == ["connector"]
    t, _ = summary("06032U100GAT2A", "", "C2, C3, C4")
    assert t == ["capacitor"]
    t, p = summary("06032U100GAT2A", "")
    assert t == [] and p == {}  # nothing known -> nothing invented
    assert extract.fill_unknown({}, ["resistor"])["resistance"] == extract.UNKNOWN
    for generic in ("RES-2", "CAP-NP-2", "Resistor", "JUMPER", "Resistor 1k +/-1% 0603 100 mW"):
        assert extract.is_generic_name(generic)
    assert not extract.is_generic_name("0R3J")


def test_scanner_filters_and_ecia():
    assert not useful("017") and not useful("PH") and not useful("38099")
    assert useful("092067248") and useful("TPS2553DBVR-1")
    f = parse_ecia("[)>␞06␝K38099␝14K017␝PTPS2553DBVR-1␝Q10␝11K092067248␝4LPH␝1VTI␞␄")
    assert f["customer_part"] == "TPS2553DBVR-1" and f["manufacturer"] == "TI" and f["quantity"] == "10"
    f = parse_ecia("[)>\x1e06\x1d1PABC123\x1dPXYZ\x1e\x04")
    assert f["mpn"] == "ABC123" and f["customer_part"] == "XYZ"


def test_decode_sample_labels():
    expected = {"1.jpg": "TPS2553DBVR-1", "2.jpg": "667-ECA-2AM220", "3.jpg": "708-CSR1206FKR500", "4.jpg": "BAS316WS"}
    for name, code in expected.items():
        res = decode_image((EXAMPLES / "scanner" / name).read_bytes())
        assert code in res["candidates"], (name, res["candidates"])
        assert all(useful(c) for c in res["candidates"])
