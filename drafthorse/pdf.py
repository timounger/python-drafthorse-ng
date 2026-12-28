# Based on code of the factur-x Python package:
# Copyright 2016-2018, Alexis de Lattre <alexis.delattre@akretion.com>
# Modified for ZUGFeRD and Python 3 by Raphael Michel, 2018
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#    * Redistributions of source code must retain the above copyright
#      notice, this list of conditions and the following disclaimer.
#    * Redistributions in binary form must reproduce the above copyright
#      notice, this list of conditions and the following disclaimer in the
#      documentation and/or other materials provided with the distribution.
#    * The name of the authors may not be used to endorse or promote products
#      derived from this software without specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
# "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
# LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
# A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
# HOLDERS OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
# SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
# LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
# DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
# THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
# (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
import logging
import os
import re
from datetime import datetime, timezone
from io import BytesIO
from lxml import etree
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
    create_string_object,
)
from xml.sax.saxutils import escape as xml_escape

from drafthorse.models import NS_RSM
from drafthorse.xmp_schema import XMP_SCHEMA

logger = logging.getLogger("drafthorse")

# Names defined by the specifications, in the order of preference
XML_FILENAMES = ("factur-x.xml", "xrechnung.xml", "zugferd-invoice.xml")

PROFILES = ("MINIMUM", "BASIC WL", "BASIC", "EN 16931", "EXTENDED", "XRECHNUNG")


def attach_xml(original_pdf, xml_data, level=None, metadata=None, lang=None):
    """
    Create the ZUGFeRD invoice by attaching
    the input XML and proper metadata
    :param original_pdf: Input PDF
    :param xml_data: Input XML
    :param level: optional Factur-X profile level
    one of ``{'MINIMUM', 'BASIC WL', 'BASIC', 'EN 16931', 'EXTENDED', 'XRECHNUNG'}``.
    If omitted, autodetection is performed
    :type level: string
    :param metadata: optional dict with user defined PDF metadata
    for fields "author", "keywords", "title", "subject", "creator" and "producer". If metadata is None (default value),
    this lib will generate some metadata by extracting relevant info from the Factur-X/Order-X XML.
    Here is an example for the metadata argument:
    ```
    pdf_metadata = {
        'author': 'MyCompany',
        'keywords': 'Factur-X, Invoice',
        'title': 'MyCompany: Invoice I1242',
        'creator': 'My Company Application',
        'producer': 'My company Accountant',
        'subject':
          'Factur-X invoice I1242 dated 2017-08-17 issued by MyCompany',
    }
    ```
    :type metadata: dict
    :param lang: Language identifier in RFC 3066 format to specify the
    natural language of the PDF document. Used by PDF readers for blind people.
    Example: en-US or fr-FR
    :type lang: string
    :return: Output PDF containing the metadata and XML
    """
    if not isinstance(original_pdf, bytes):
        raise TypeError("Please supply original PDF as bytes.")
    if not isinstance(xml_data, bytes):
        raise TypeError("Please supply XML data as bytes.")

    reader = PdfReader(BytesIO(original_pdf))
    output = PdfWriter()

    # PDF/A-3 is based on PDF 1.7, keep a higher version of the input PDF
    version = max(reader.pdf_header[5:8], "1.6")
    output._header = "%PDF-{}".format(version).encode()
    output.append_pages_from_reader(reader)

    # PDF/A requires a file identifier in the trailer
    output.generate_file_identifiers()

    # Extract metadata from XML
    pdf_metadata, profile, version = _extract_xml_info(xml_data, level, metadata)

    # Extract output intents from input PDF
    output_intents = _get_original_output_intents(reader)
    if not output_intents:
        # PDF/A requires an output intent for device dependent colours
        logger.info("Input PDF has no output intent, adding sRGB")
        output_intents = [_default_output_intent()]

    _update_metadata_add_attachment(
        output, xml_data, pdf_metadata, profile, output_intents, lang, version
    )

    outbuffer = BytesIO()
    output.write(outbuffer)
    outbuffer.seek(0)
    return outbuffer.read()


def extract_xml(pdf):
    """
    Extract the invoice XML from a ZUGFeRD / Factur-X PDF
    Attachments that are not a Cross Industry Invoice are ignored. The XML is
    neither validated nor changed, use ``Document.parse`` to read it.
    :param pdf: Input PDF
    :return: XML data as bytes or None if the PDF does not contain an invoice
    """
    if not isinstance(pdf, bytes):
        raise TypeError("Please supply PDF as bytes.")

    invoices = [
        (name.lower(), data)
        for name, data in _get_attachments(PdfReader(BytesIO(pdf)))
        if _is_invoice_xml(data)
    ]
    for filename in XML_FILENAMES:
        for name, data in invoices:
            if name == filename:
                return data
    return invoices[0][1] if invoices else None


def _get_attachments(reader):
    """
    Get the attachments of the document and the associated files of the catalog.
    Some PDFs only contain one of them.
    :return: List of file name and content
    """
    attachments = [
        (name, data) for name, files in reader.attachments.items() for data in files
    ]
    associated_files = reader.trailer["/Root"].get("/AF")
    if associated_files is not None:
        for filespec in associated_files.get_object():
            filespec = filespec.get_object()
            embedded_files = filespec.get("/EF", DictionaryObject()).get_object()
            stream = embedded_files.get("/F", embedded_files.get("/UF"))
            if stream is not None:
                name = filespec.get("/UF", filespec.get("/F", ""))
                attachments.append((str(name), stream.get_object().get_data()))
    return attachments


def _is_invoice_xml(data):
    """
    Check if an attachment is a Cross Industry Invoice
    """
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(data, parser)
    except (etree.XMLSyntaxError, ValueError):
        return False
    return root.tag == "{%s}CrossIndustryInvoice" % NS_RSM


def _default_output_intent():
    """
    Create an sRGB output intent as used for PDF/A
    :return: Output intent and destination output profile
    """
    icc = os.path.join(os.path.dirname(__file__), "schema", "icc", "sRGB-v2-micro.icc")
    with open(icc, "rb") as f:
        profile = DecodedStreamObject()
        profile.set_data(f.read())
    profile.update({NameObject("/N"): NumberObject(3)})
    output_intent = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/OutputIntent"),
            NameObject("/S"): NameObject("/GTS_PDFA1"),
            NameObject("/OutputConditionIdentifier"): create_string_object(
                "sRGB IEC61966-2.1"
            ),
            NameObject("/RegistryName"): create_string_object("http://www.color.org"),
            NameObject("/Info"): create_string_object("sRGB IEC61966-2.1"),
        }
    )
    return output_intent, profile


def _get_original_output_intents(original_pdf):
    """
    Get output intents from input PDF
    :param original_pdf: Input PDF
    :return: Output PDF metadata information
    """
    output_intents = []
    try:
        pdf_root = original_pdf.trailer["/Root"]
        ori_output_intents = pdf_root["/OutputIntents"]
        for ori_output_intent in ori_output_intents:
            ori_output_intent_dict = ori_output_intent.get_object()
            dest_output_profile_dict = ori_output_intent_dict[
                "/DestOutputProfile"
            ].get_object()
            output_intents.append((ori_output_intent_dict, dest_output_profile_dict))
    except KeyError as ex:
        logger.debug("Data missing from PDF: %s", ex)
    except Exception as ex:
        logger.exception(ex)
    return output_intents


def _prepare_pdf_metadata_txt(pdf_metadata):
    """
    Create PDF info for the Document Properties section
    :param pdf_metadata: Metadata
    :return: PDF info
    """
    pdf_date = datetime.now(tz=timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
    return {
        "/Author": pdf_metadata.get("author", ""),
        "/CreationDate": pdf_date,
        "/Creator": pdf_metadata.get("creator", "python-drafthorse"),
        "/Keywords": pdf_metadata.get("keywords", ""),
        "/ModDate": pdf_date,
        "/Subject": pdf_metadata.get("subject", ""),
        "/Title": pdf_metadata.get("title", ""),
    }


def _xml_filename(profile):
    # In the profile XRECHNUNG the embedded file must be named xrechnung.xml
    return "xrechnung.xml" if profile == "XRECHNUNG" else "factur-x.xml"


def _prepare_xmp_metadata(profile, pdf_metadata, version="1.0"):
    """
    Prepare pdf metadata using the FACTUR-X XMP extension schema
    :param profile: Invoice profile
    :param pdf_metadata: PDF metadata
    :param version: Version of the embedded XML document
    :return: metadata XML
    """
    # Input metadata gets embedded in the XMP metadata inside XML nodes.
    # All values _should_ be strings, but that's not asserted anywhere so convert just in case
    escaped_metadata = {
        key: xml_escape(str(value)) for key, value in pdf_metadata.items()
    }

    xml_str = XMP_SCHEMA.format(
        title=escaped_metadata.get("title", ""),
        author=escaped_metadata.get("author", ""),
        subject=escaped_metadata.get("subject", ""),
        producer=escaped_metadata.get("producer", "pypdf"),
        creator_tool=escaped_metadata.get("creator", "python-drafthorse"),
        timestamp=datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        urn="urn:factur-x:pdfa:CrossIndustryDocument:invoice:1p0#",
        documenttype="INVOICE",
        xml_filename=_xml_filename(profile),
        version=version,
        xmp_level=profile,
    )
    return xml_str.encode("utf-8")


def _update_metadata_add_attachment(
    pdf_filestream,
    facturx_xml_str,
    pdf_metadata,
    facturx_level,
    output_intents,
    lang=None,
    version="1.0",
):
    """
    Update PDF metadata and attach XML file
    :param pdf_filestream: PDF data
    :param facturx_xml_str: XML data
    :param pdf_metadata: PDF metadata
    :param facturx_level: Invoice profile
    :param output_intents: Output intents from input PDF
    :param lang: Language identifier in RFC 3066 format
    :param version: Version of the embedded XML document
    """
    # Disable encoding
    # md5sum = hashlib.md5(facturx_xml_str).hexdigest()
    # md5sum_obj = create_string_object(md5sum)
    pdf_date = datetime.now(tz=timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
    params_dict = DictionaryObject(
        {
            # NameObject('/CheckSum'): md5sum_obj,
            NameObject("/ModDate"): create_string_object(pdf_date),
            NameObject("/CreationDate"): create_string_object(pdf_date),
            NameObject("/Size"): NumberObject(len(facturx_xml_str)),
        }
    )
    file_entry = DecodedStreamObject()
    file_entry.set_data(facturx_xml_str)
    file_entry.update(
        {
            NameObject("/Type"): NameObject("/EmbeddedFile"),
            NameObject("/Params"): params_dict,
            NameObject("/Subtype"): NameObject("/text/xml"),
        }
    )
    file_entry_obj = pdf_filestream._add_object(file_entry)
    # The Filespec entry
    ef_dict = DictionaryObject(
        {NameObject("/F"): file_entry_obj, NameObject("/UF"): file_entry_obj}
    )

    fname_obj = create_string_object(_xml_filename(facturx_level))
    filespec_dict = DictionaryObject(
        {
            NameObject("/AFRelationship"): NameObject(
                "/Data" if facturx_level in ("BASIC WL", "MINIMUM") else "/Alternative"
            ),
            NameObject("/Desc"): create_string_object(
                "Invoice metadata conforming to ZUGFeRD standard (https://www.ferd-net.de/)"
            ),
            NameObject("/Type"): NameObject("/Filespec"),
            NameObject("/F"): fname_obj,
            NameObject("/EF"): ef_dict,
            NameObject("/UF"): fname_obj,
        }
    )
    filespec_obj = pdf_filestream._add_object(filespec_dict)
    name_arrayobj_cdict = {fname_obj: filespec_obj}
    name_arrayobj_content_sort = sorted(name_arrayobj_cdict.items(), key=lambda x: x[0])
    name_arrayobj_content_final = []
    af_list = []
    for fname_obj, filespec_obj in name_arrayobj_content_sort:
        name_arrayobj_content_final += [fname_obj, filespec_obj]
        af_list.append(filespec_obj)
    embedded_files_names_dict = DictionaryObject(
        {NameObject("/Names"): ArrayObject(name_arrayobj_content_final)}
    )
    # Then create the entry for the root, as it needs a
    # reference to the Filespec
    embedded_files_dict = DictionaryObject(
        {NameObject("/EmbeddedFiles"): embedded_files_names_dict}
    )
    res_output_intents = []
    for output_intent_dict, dest_output_profile_dict in output_intents:
        dest_output_profile_obj = pdf_filestream._add_object(dest_output_profile_dict)
        # TODO detect if there are no other objects in output_intent_dest_obj
        # than /DestOutputProfile
        output_intent_dict.update(
            {NameObject("/DestOutputProfile"): dest_output_profile_obj}
        )
        output_intent_obj = pdf_filestream._add_object(output_intent_dict)
        res_output_intents.append(output_intent_obj)
    # Update the root
    metadata_xml_str = _prepare_xmp_metadata(facturx_level, pdf_metadata, version)
    metadata_file_entry = DecodedStreamObject()
    metadata_file_entry.set_data(metadata_xml_str)
    metadata_file_entry.update(
        {
            NameObject("/Subtype"): NameObject("/XML"),
            NameObject("/Type"): NameObject("/Metadata"),
        }
    )
    metadata_obj = pdf_filestream._add_object(metadata_file_entry)
    af_value_obj = pdf_filestream._add_object(ArrayObject(af_list))
    pdf_filestream._root_object.update(
        {
            NameObject("/AF"): af_value_obj,
            NameObject("/Metadata"): metadata_obj,
            NameObject("/Names"): embedded_files_dict,
            # show attachments when opening PDF
            NameObject("/PageMode"): NameObject("/UseAttachments"),
        }
    )
    if res_output_intents:
        pdf_filestream._root_object.update(
            {NameObject("/OutputIntents"): ArrayObject(res_output_intents)}
        )
    if lang:
        pdf_filestream._root_object.update(
            {
                NameObject("/Lang"): create_string_object(lang.replace("_", "-")),
            }
        )
    metadata_txt_dict = _prepare_pdf_metadata_txt(pdf_metadata)
    pdf_filestream.add_metadata(metadata_txt_dict)


def _extract_xml_info(xml_data, level=None, metadata=None):
    """
    Extract metadata and profile from XML further added to the PDF
    :param xml_data: XML data
    :param level: optional Factur-X profile level
       one of {MINIMUM, BASIC WL, BASIC, EN 16931, EXTENDED, XRECHNUNG}
       if omitted autodetection is performed
    :param metadata: optional dict with user defined pdf_metadata
        for fields "author", "keywords", "title" and "subject"
    :return: Metadata, profile and version of the XML document
    """

    xml_etree = etree.fromstring(xml_data)
    namespaces = xml_etree.nsmap

    # get metadata
    number_xpath = xml_etree.xpath(
        "//rsm:ExchangedDocument/ram:ID", namespaces=namespaces
    )
    number = number_xpath[0].text
    seller_xpath = xml_etree.xpath(
        "//ram:ApplicableHeaderTradeAgreement/ram:SellerTradeParty/ram:Name",
        namespaces=namespaces,
    )
    seller = seller_xpath[0].text

    if metadata is None:
        metadata = {}
    pdf_metadata = {
        "author": metadata.get("author", seller),
        "keywords": metadata.get("keywords", "Factur-X"),
        "title": metadata.get("title", number),
        "subject": metadata.get("subject", number),
        "producer": metadata.get("producer", "pypdf"),
        "creator": metadata.get("creator", "python-drafthorse"),
    }

    # get profile
    doc_id_xpath = xml_etree.xpath(
        "//rsm:ExchangedDocumentContext"
        "/ram:GuidelineSpecifiedDocumentContextParameter"
        "/ram:ID",
        namespaces=namespaces,
    )
    doc_id = (doc_id_xpath[0].text or "").strip()

    if level is None:
        profile = _detect_profile(doc_id)
    else:
        profile = _normalize_level(level)
    logger.info("Factur-X profile detected from XML: %s", profile)

    version = "1.0"
    if profile == "XRECHNUNG":
        # fx:Version is the version of the XRechnung, e.g. 3p0
        match = re.search(r"xrechnung_(\d+)\.(\d+)", doc_id)
        if match:
            version = "{}p{}".format(*match.groups())
        else:
            logger.warning("Could not detect XRechnung version from %s", doc_id)

    return pdf_metadata, profile, version


def _detect_profile(doc_id):
    """
    Detect the Factur-X profile from the guideline ID (BT-24)
    :param doc_id: Guideline ID
    :return: Profile as used for fx:ConformanceLevel
    """
    parts = doc_id.split(":")
    last = parts[-1]
    if last == "basicwl":
        return "BASIC WL"
    if last in ("minimum", "basic", "extended"):
        return last.upper()
    if last.startswith("xrechnung"):
        return "XRECHNUNG"
    if len(parts) >= 2 and parts[-2] == "en16931":
        return "EN 16931"
    raise ValueError("Invalid XML profile!")


def _normalize_level(level):
    """
    Normalize a profile level given by the user, e.g. BASIC-WL or EN16931
    :param level: Profile level
    :return: Profile as used for fx:ConformanceLevel
    """
    profile = level.upper().replace("_", " ").replace("-", " ")
    profile = {"BASICWL": "BASIC WL", "EN16931": "EN 16931"}.get(profile, profile)
    if profile not in PROFILES:
        raise ValueError("Invalid profile level {}".format(level))
    return profile
