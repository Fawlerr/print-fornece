"""XML da NFS-e Nacional (leiaute 1.01): DPS, pedido de cancelamento (e101101), assinatura e compactação.

Conferido em 30/11/2026 contra os XSD oficiais 1.01 (``apps/fiscal/xsd/1.01``) — ver ``docs/fiscal/nfse-nacional.md``:
- namespace padrão ``http://www.sped.fazenda.gov.br/nfse``, sem prefixos (a Sefin rejeita prefixos: E1228);
- ``infDPS/@Id`` = "DPS" + cMun(7) + tpInsc(1) + inscrição(14) + série(5) + nDPS(15) = 45 posições;
- ``infPedReg/@Id`` = "PRE" + chave de acesso(50) + código do evento(6);
- XMLDSig envelopada, RSA-SHA256, digest SHA-256, C14N inclusiva, ``Signature`` irmã do elemento assinado;
- mensagens trocadas com a API em GZip + Base64.
"""
from __future__ import annotations

import base64
import gzip
from functools import lru_cache
from pathlib import Path
from typing import Any

from lxml import etree

NS = "http://www.sped.fazenda.gov.br/nfse"
DS_NS = "http://www.w3.org/2000/09/xmldsig#"
LAYOUT_VERSION = "1.01"
APP_VERSION = "PrintFornece-1.0"  # verAplic: até 20 caracteres
XSD_DIR = Path(__file__).resolve().parent / "xsd" / LAYOUT_VERSION
CANCEL_EVENT = "101101"
CANCEL_DESCRIPTION = "Cancelamento de NFS-e"


class XmlValidationError(ValueError):
    """O XML não confere com o XSD oficial (nada é enviado ao governo)."""


def _el(parent, tag: str, text: Any = None):
    element = etree.SubElement(parent, f"{{{NS}}}{tag}")
    if text is not None:
        element.text = str(text)
    return element


def _opt(parent, tag: str, value: Any) -> None:
    if value not in (None, ""):
        _el(parent, tag, value)


def dps_id(municipality_ibge: str, document: str, series: int, number: int) -> str:
    kind = "2" if len(document) == 14 else "1"
    return f"DPS{municipality_ibge:0>7}{kind}{document:0>14}{int(series):05d}{int(number):015d}"


def build_dps(payload: dict[str, Any]):
    """Monta a DPS (sem assinatura) a partir do payload do ``builder``. Ordem dos elementos = XSD."""
    dps = payload["dps"]
    root = etree.Element(f"{{{NS}}}DPS", nsmap={None: NS})
    root.set("versao", LAYOUT_VERSION)
    inf = _el(root, "infDPS")
    inf.set("Id", dps["id"])
    _el(inf, "tpAmb", payload["tpAmb"])
    _el(inf, "dhEmi", dps["dhEmi"])
    _el(inf, "verAplic", APP_VERSION)
    _el(inf, "serie", dps["serie"])
    _el(inf, "nDPS", dps["numero"])
    _el(inf, "dCompet", dps["dCompet"])
    _el(inf, "tpEmit", "1")  # 1 = o próprio prestador emite
    _el(inf, "cLocEmi", dps["cLocEmi"])

    prest = payload["prestador"]
    p = _el(inf, "prest")
    _el(p, "CNPJ", prest["CNPJ"])
    _opt(p, "IM", prest.get("IM"))
    reg = _el(p, "regTrib")
    _el(reg, "opSimpNac", prest["opSimpNac"])
    _opt(reg, "regApTribSN", prest.get("regApTribSN"))
    _el(reg, "regEspTrib", prest["regEspTrib"])

    toma = payload["tomador"]
    t = _el(inf, "toma")
    _el(t, toma["tipo"], toma["documento"])
    _opt(t, "IM", toma.get("IM"))
    _el(t, "xNome", toma["xNome"])
    end = toma.get("end")
    if end:
        e = _el(t, "end")
        nac = _el(e, "endNac")
        _el(nac, "cMun", end["cMun"])
        _el(nac, "CEP", end["CEP"])
        _el(e, "xLgr", end["xLgr"])
        _el(e, "nro", end["nro"])
        _opt(e, "xCpl", end.get("xCpl"))
        _el(e, "xBairro", end["xBairro"])
    _opt(t, "fone", toma.get("fone"))
    _opt(t, "email", toma.get("email"))

    serv = payload["servico"]
    s = _el(inf, "serv")
    loc = _el(s, "locPrest")
    _el(loc, "cLocPrestacao", serv["cLocPrestacao"])
    c = _el(s, "cServ")
    _el(c, "cTribNac", serv["cTribNac"])
    _opt(c, "cTribMun", serv.get("cTribMun"))
    _el(c, "xDescServ", serv["xDescServ"])
    _opt(c, "cNBS", serv.get("cNBS"))

    val = payload["valores"]
    v = _el(inf, "valores")
    vsp = _el(v, "vServPrest")
    _el(vsp, "vServ", val["vServ"])
    trib = _el(v, "trib")
    tm = _el(trib, "tribMun")
    _el(tm, "tribISSQN", val["tribISSQN"])
    _el(tm, "tpRetISSQN", val["tpRetISSQN"])
    _opt(tm, "pAliq", val.get("pAliq"))
    tot = _el(trib, "totTrib")
    if val.get("pTotTribSN"):
        _el(tot, "pTotTribSN", val["pTotTribSN"])
    else:
        _el(tot, "indTotTrib", "0")

    ibs = payload.get("ibscbs")
    if ibs:
        g = _el(inf, "IBSCBS")
        _el(g, "finNFSe", ibs["finNFSe"])
        _opt(g, "indFinal", ibs.get("indFinal"))
        _el(g, "cIndOp", ibs["cIndOp"])
        _el(g, "indDest", ibs["indDest"])
        gv = _el(g, "valores")
        gt = _el(_el(gv, "trib"), "gIBSCBS")
        _el(gt, "CST", ibs["CST"])
        _el(gt, "cClassTrib", ibs["cClassTrib"])
    return root


def build_cancel_request(*, environment_code: str, author_cnpj: str, access_key: str, reason_code: str, reason: str, when: str):
    root = etree.Element(f"{{{NS}}}pedRegEvento", nsmap={None: NS})
    root.set("versao", LAYOUT_VERSION)
    inf = _el(root, "infPedReg")
    inf.set("Id", f"PRE{access_key}{CANCEL_EVENT}")
    _el(inf, "tpAmb", environment_code)
    _el(inf, "verAplic", APP_VERSION)
    _el(inf, "dhEvento", when)
    _el(inf, "CNPJAutor", author_cnpj)
    _el(inf, "chNFSe", access_key)
    ev = _el(inf, f"e{CANCEL_EVENT}")
    _el(ev, "xDesc", CANCEL_DESCRIPTION)
    _el(ev, "cMotivo", reason_code)
    _el(ev, "xMotivo", reason)
    return root


@lru_cache(maxsize=4)
def _schema(name: str) -> etree.XMLSchema:
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    return etree.XMLSchema(etree.parse(str(XSD_DIR / name), parser))


def validate(root, schema_name: str) -> None:
    schema = _schema(schema_name)
    if not schema.validate(root):
        errors = "; ".join(f"{e.path or ''} {e.message}".strip() for e in list(schema.error_log)[:5])
        raise XmlValidationError(f"XML fora do leiaute oficial: {errors}")


C14N = "http://www.w3.org/TR/2001/REC-xml-c14n-20010315"
ENVELOPED = "http://www.w3.org/2000/09/xmldsig#enveloped-signature"
RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"


def _ds(parent, tag: str, text: str | None = None, **attrs):
    element = etree.SubElement(parent, f"{{{DS_NS}}}{tag}", attrib=attrs or None)
    if text is not None:
        element.text = text
    return element


def sign(root, key, cert):
    """Assina o primeiro filho (``infDPS``/``infPedReg``) com XMLDSig envelopada.

    A ``Signature`` fica como irmã do elemento assinado, no namespace do xmldsig como namespace
    PADRÃO (sem prefixo ``ds:`` — a Sefin rejeita prefixos, regra E1228). Implementado com lxml
    (C14N inclusiva) + cryptography para controlar exatamente o XML gerado (o signxml cria a
    ``Signature`` sem namespace quando o xmldsig é o namespace padrão).
    """
    import hashlib

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    target = root[0]
    reference_id = target.get("Id")
    for old in root.findall(f"{{{DS_NS}}}Signature"):
        root.remove(old)
    digest = base64.b64encode(hashlib.sha256(etree.tostring(target, method="c14n")).digest()).decode()

    signature = etree.SubElement(root, f"{{{DS_NS}}}Signature", nsmap={None: DS_NS})
    signed_info = _ds(signature, "SignedInfo")
    _ds(signed_info, "CanonicalizationMethod", Algorithm=C14N)
    _ds(signed_info, "SignatureMethod", Algorithm=RSA_SHA256)
    ref = _ds(signed_info, "Reference", URI=f"#{reference_id}")
    transforms = _ds(ref, "Transforms")
    _ds(transforms, "Transform", Algorithm=ENVELOPED)
    _ds(transforms, "Transform", Algorithm=C14N)
    _ds(ref, "DigestMethod", Algorithm=SHA256)
    _ds(ref, "DigestValue", digest)

    signed_bytes = etree.tostring(signed_info, method="c14n")
    value = key.sign(signed_bytes, padding.PKCS1v15(), hashes.SHA256())
    _ds(signature, "SignatureValue", base64.b64encode(value).decode())
    der = cert.public_bytes(serialization.Encoding.DER)
    x509_data = _ds(_ds(signature, "KeyInfo"), "X509Data")
    _ds(x509_data, "X509Certificate", base64.b64encode(der).decode())
    return root


def verify_signature(xml: bytes) -> bool:
    """Confere a assinatura de um XML assinado por ``sign`` (usado nos testes e no diagnóstico)."""
    import hashlib

    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(xml, parser)
    ns = {"ds": DS_NS}
    signature = root.find("ds:Signature", ns)
    if signature is None:
        return False
    target = root[0]
    reference = signature.find("ds:SignedInfo/ds:Reference", ns)
    if reference is None or reference.get("URI") != f"#{target.get('Id')}":
        return False
    digest = base64.b64encode(hashlib.sha256(etree.tostring(target, method="c14n")).digest()).decode()
    if digest != reference.findtext("ds:DigestValue", namespaces=ns):
        return False
    cert = x509.load_der_x509_certificate(base64.b64decode(signature.findtext("ds:KeyInfo/ds:X509Data/ds:X509Certificate", namespaces=ns)))
    signed_info = etree.tostring(signature.find("ds:SignedInfo", ns), method="c14n")
    try:
        cert.public_key().verify(base64.b64decode(signature.findtext("ds:SignatureValue", namespaces=ns)), signed_info, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        return False
    return True


def to_bytes(root) -> bytes:
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8")


def gzip_b64(data: bytes) -> str:
    return base64.b64encode(gzip.compress(data)).decode("ascii")


def ungzip_b64(text: str) -> bytes:
    raw = base64.b64decode(text)
    try:
        return gzip.decompress(raw)
    except OSError:
        return raw


def parse_nfse(xml: bytes) -> dict[str, str]:
    """Número, chave e situação da NFS-e autorizada (XML devolvido pela Sefin)."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(xml, parser)
    ns = {"n": NS}
    inf = root.find(".//n:infNFSe", ns)
    data = {"number": "", "access_key": "", "status_code": ""}
    if inf is not None:
        data["access_key"] = (inf.get("Id") or "").removeprefix("NFS")
        data["number"] = (inf.findtext("n:nNFSe", default="", namespaces=ns) or "").strip()
        data["status_code"] = (inf.findtext("n:cStat", default="", namespaces=ns) or "").strip()
    return data
