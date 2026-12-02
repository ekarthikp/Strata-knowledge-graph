"""Independent reader of ECU configuration values (xml.etree, not Strata) used to build reference answers."""
import xml.etree.ElementTree as ET
from collections import defaultdict
NS = "{http://autosar.org/schema/r4.0}"
def t(e, tag):
    x = e.find(NS + tag)
    return x.text.strip() if x is not None and x.text else None
def load(path):
    root = ET.parse(path).getroot()
    out = {}  # container path -> {"def": defname, "params": {name: [values]}, "refs": {name: [targets]}, "line": None}
    def walk(e, prefix):
        for ch in e:
            tag = ch.tag.replace(NS, "")
            if tag in ("AR-PACKAGE", "ECUC-MODULE-CONFIGURATION-VALUES", "ECUC-CONTAINER-VALUE"):
                name = t(ch, "SHORT-NAME")
                p = f"{prefix}/{name}"
                d = t(ch, "DEFINITION-REF")
                rec = out[p] = {"def": d.rsplit("/", 1)[-1] if d else tag, "params": defaultdict(list), "refs": defaultdict(list)}
                for pv in ch.findall(f"{NS}PARAMETER-VALUES/*"):
                    rec["params"][t(pv, "DEFINITION-REF").rsplit("/", 1)[-1]].append(t(pv, "VALUE"))
                for rv in ch.findall(f"{NS}REFERENCE-VALUES/*"):
                    rec["refs"][t(rv, "DEFINITION-REF").rsplit("/", 1)[-1]].append(t(rv, "VALUE-REF"))
                walk(ch, p)
            else:
                walk(ch, prefix)
    walk(root, "")
    return out
