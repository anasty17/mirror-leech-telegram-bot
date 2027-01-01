"""Direct link generators, one module per host.

direct_link_generator() picks the host handler for a link. To add a host,
add a module here and a branch in the dispatcher below."""

from urllib.parse import urlparse
from ....ext_utils.exceptions import DirectDownloadLinkException
from ....ext_utils.links_utils import is_share_link
from ..mega_client import is_mega_link
from ..url_shortener_bypass import bypass_shortener, is_url_shortener

from .akmfiles import akmfiles
from .berkasdrive import berkasdrive
from .buzzheavier import buzzheavier
from .devuploads import devuploads
from .doods import doods
from .easyupload import easyupload
from .fichier import fichier
from .filelions import filelions_and_streamwish
from .filepress import filepress
from .fuckingfast import fuckingfast_dl
from .github import github
from .gofile import gofile
from .hxfile import hxfile
from .koramaup import koramaup
from .krakenfiles import krakenfiles
from .linkbox import linkBox
from .lulacloud import lulacloud
from .mediafile import mediafile
from .mediafire import mediafire
from .mega import mega
from .mp4upload import mp4upload
from .onedrive import onedrive
from .osdn import osdn
from .pcloud import pcloud
from .pixeldrain import pixeldrain
from .qiwi import qiwi
from .racaty import racaty
from .send_cm import send_cm
from .sharer_scraper import sharer_scraper
from .shrdsk import shrdsk
from .solidfiles import solidfiles
from .streamhub import streamhub
from .streamtape import streamtape
from .streamvid import streamvid
from .swisstransfer import swisstransfer
from .terabox import terabox
from .tmpsend import tmpsend
from .transfer_it import transfer_it
from .uploadee import uploadee
from .uploadhaven import uploadhaven
from .wetransfer import wetransfer
from .yandex_disk import yandex_disk


def direct_link_generator(link, password="", _depth=0):
    """direct links generator, password is the -ap value for protected links"""
    domain = urlparse(link).hostname
    if not domain:
        raise DirectDownloadLinkException("ERROR: Invalid URL")
    elif is_url_shortener(domain):
        if _depth >= 3:
            raise DirectDownloadLinkException("ERROR: Too many shortener redirects")
        resolved = bypass_shortener(link)
        try:
            return direct_link_generator(resolved, password, _depth + 1)
        except DirectDownloadLinkException as e:
            if str(e).startswith("ERROR: No Direct link function found"):
                return resolved
            raise
    elif "yadi.sk" in link or "disk.yandex." in link:
        return yandex_disk(link)
    elif "buzzheavier.com" in domain:
        return buzzheavier(link)
    elif "devuploads" in domain:
        return devuploads(link)
    elif "lulacloud.com" in domain:
        return lulacloud(link)
    elif "uploadhaven" in domain:
        return uploadhaven(link)
    elif "fuckingfast.co" in domain:
        return fuckingfast_dl(link)
    elif "mediafile.cc" in domain:
        return mediafile(link)
    elif "mediafire.com" in domain:
        return mediafire(link, password=password)
    elif "osdn.net" in domain:
        return osdn(link)
    elif "github.com" in domain:
        return github(link)
    elif "transfer.it" in domain:
        return transfer_it(link)
    elif "hxfile.co" in domain:
        return hxfile(link)
    elif "1drv.ms" in domain:
        return onedrive(link)
    elif any(x in domain for x in ["pixeldrain.com", "pixeldra.in"]):
        return pixeldrain(link)
    elif "racaty" in domain:
        return racaty(link)
    elif "1fichier.com" in domain:
        return fichier(link, password)
    elif "solidfiles.com" in domain:
        return solidfiles(link)
    elif "krakenfiles.com" in domain:
        return krakenfiles(link)
    elif "upload.ee" in domain:
        return uploadee(link)
    elif "gofile.io" in domain:
        return gofile(link, password)
    elif "send.cm" in domain:
        return send_cm(link, password)
    elif "tmpsend.com" in domain:
        return tmpsend(link)
    elif "easyupload.io" in domain:
        return easyupload(link, password)
    elif "streamvid.net" in domain:
        return streamvid(link)
    elif "shrdsk.me" in domain:
        return shrdsk(link)
    elif "u.pcloud.link" in domain:
        return pcloud(link)
    elif "qiwi.gg" in domain:
        return qiwi(link)
    elif "mp4upload.com" in domain:
        return mp4upload(link)
    elif "berkasdrive.com" in domain:
        return berkasdrive(link)
    elif "swisstransfer.com" in domain:
        return swisstransfer(link)
    elif is_mega_link(link):
        return mega(link, password)
    elif "koramaup.com" in domain:
        return koramaup(link)
    elif any(x in domain for x in ["akmfiles.com", "akmfls.xyz"]):
        return akmfiles(link)
    elif any(
        x in domain
        for x in [
            "dood.watch",
            "doodstream.com",
            "dood.to",
            "dood.so",
            "dood.cx",
            "dood.la",
            "dood.ws",
            "dood.sh",
            "doodstream.co",
            "dood.pm",
            "dood.wf",
            "dood.re",
            "dood.video",
            "dooood.com",
            "dood.yt",
            "doods.yt",
            "dood.stream",
            "doods.pro",
            "ds2play.com",
            "d0o0d.com",
            "ds2video.com",
            "do0od.com",
            "d000d.com",
            "playmogo.com",
        ]
    ):
        return doods(link)
    elif any(
        x in domain
        for x in [
            "streamtape.com",
            "streamtape.co",
            "streamtape.cc",
            "streamtape.to",
            "streamtape.net",
            "streamta.pe",
            "streamtape.xyz",
        ]
    ):
        return streamtape(link)
    elif any(x in domain for x in ["wetransfer.com", "we.tl"]):
        return wetransfer(link)
    elif any(
        x in domain
        for x in [
            "terabox.com",
            "nephobox.com",
            "4funbox.com",
            "mirrobox.com",
            "momerybox.com",
            "teraboxapp.com",
            "1024tera.com",
            "terabox.app",
            "gibibox.com",
            "goaibox.com",
            "terasharelink.com",
            "teraboxlink.com",
            "freeterabox.com",
            "1024terabox.com",
            "teraboxshare.com",
            "terafileshare.com",
            "terabox.club",
        ]
    ):
        return terabox(link)
    elif any(
        x in domain
        for x in [
            "filelions.co",
            "filelions.site",
            "filelions.live",
            "filelions.to",
            "mycloudz.cc",
            "cabecabean.lol",
            "filelions.online",
            "embedwish.com",
            "kitabmarkaz.xyz",
            "wishfast.top",
            "streamwish.to",
            "kissmovies.net",
        ]
    ):
        return filelions_and_streamwish(link)
    elif any(x in domain for x in ["streamhub.ink", "streamhub.to"]):
        return streamhub(link)
    elif any(
        x in domain
        for x in [
            "linkbox.to",
            "lbx.to",
            "teltobx.net",
            "telbx.net",
            "linkbox.cloud",
            "linkbox.zone",
        ]
    ):
        return linkBox(link)
    elif is_share_link(link):
        return filepress(link) if "filepress" in domain else sharer_scraper(link)
    elif any(
        x in domain
        for x in [
            "anonfiles.com",
            "zippyshare.com",
            "letsupload.io",
            "hotfile.io",
            "bayfiles.com",
            "megaupload.nz",
            "letsupload.cc",
            "filechan.org",
            "myfile.is",
            "vshare.is",
            "rapidshare.nu",
            "lolabits.se",
            "openload.cc",
            "share-online.is",
            "upvid.cc",
            "uptobox.com",
            "uptobox.fr",
        ]
    ):
        raise DirectDownloadLinkException(f"ERROR: R.I.P {domain}")
    else:
        raise DirectDownloadLinkException(f"No Direct link function found for {link}")

