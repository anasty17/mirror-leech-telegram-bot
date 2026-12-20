from requests import post
from ....ext_utils.exceptions import DirectDownloadLinkException


def transfer_it(url):
    resp = post("https://transfer-it-thezake.vercel.app/api/post", json={"url": url})
    if resp.status_code == 200:
        return resp.json()["url"]
    else:
        raise DirectDownloadLinkException("ERROR: File Expired or File Not Found")

