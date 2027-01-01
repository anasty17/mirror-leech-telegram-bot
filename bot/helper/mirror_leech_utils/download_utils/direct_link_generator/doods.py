from cloudscraper import create_scraper
from lxml.etree import HTML
from re import search
from time import sleep
from urllib.parse import urlparse
from ....ext_utils.exceptions import DirectDownloadLinkException


def doods(url):
    if "/e/" in url:
        url = url.replace("/e/", "/d/")
    parsed_url = urlparse(url)
    with create_scraper() as session:
        try:
            html = HTML(session.get(url).text)
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While fetching token link"
            ) from e
        if not (link := html.xpath("//div[@class='download-content']//a/@href")):
            raise DirectDownloadLinkException(
                "ERROR: Token Link not found or maybe not allow to download! open in browser."
            )
        link = f"{parsed_url.scheme}://{parsed_url.hostname}{link[0]}"
        sleep(2)
        try:
            _res = session.get(link)
        except Exception as e:
            raise DirectDownloadLinkException(
                f"ERROR: {e.__class__.__name__} While fetching download link"
            ) from e
    if link := search(r"window\.open\('(\S+)'", _res.text):
        link = link.group(1)
    elif anchors := HTML(_res.text).xpath(
        "//div[contains(@class,'download-generated')]//a/@href"
    ):
        link = anchors[0]
    else:
        raise DirectDownloadLinkException("ERROR: Download link not found try again")
    return (link, [f"Referer: {parsed_url.scheme}://{parsed_url.hostname}/"])

