"""Read the declared slide count, excluding unused parts in the archive."""
from xml.etree.ElementTree import ParseError

from defusedxml.ElementTree import fromstring

PRESENTATION_NS = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main"}


def count_slides(archive):
    try:
        presentation = fromstring(archive.read("ppt/presentation.xml"))
    except (KeyError, ParseError) as error:
        raise ValueError("PPTX presentation is unreadable") from error
    return len(presentation.findall("p:sldIdLst/p:sldId", PRESENTATION_NS))
