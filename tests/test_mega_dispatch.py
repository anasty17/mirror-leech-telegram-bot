
from bot.helper.ext_utils.exceptions import DirectDownloadLinkException
from bot.helper.mirror_leech_utils.download_utils.direct_link_generator import (
    direct_link_generator,
)

def test_mega_link_becomes_the_dispatcher_marker():
    link = direct_link_generator("https://mega.nz/folder/AbCdEfGh#Zm9vYmFy/key")
    assert link == {
        "mega": {"kind": "folder", "handle": "AbCdEfGh", "key": "Zm9vYmFy"}
    }
    assert isinstance(link, dict) and link.get("mega")

def test_unrecognised_mega_link_fails_in_the_direct_link_layer():
    try:
        direct_link_generator("https://mega.nz/")
    except DirectDownloadLinkException:
        pass
    else:
        raise AssertionError("a handle-less mega link must not reach the downloader")
