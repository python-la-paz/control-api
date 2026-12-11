import base64
import html
import ipaddress
import logging
import smtplib
import socket
from email.message import EmailMessage
from email.utils import make_msgid
from io import BytesIO
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image, UnidentifiedImageError

from app.core import configuration

logger = logging.getLogger(__name__)
MAX_IMAGE_SIZE = 5 * 1024 * 1024
MAX_IMAGE_REDIRECTS = 5


def _download_image(url: str) -> tuple[bytes, str] | None:
    try:
        current_url = url
        for redirect_count in range(MAX_IMAGE_REDIRECTS + 1):
            parsed_url = urlsplit(current_url)
            if (
                parsed_url.scheme not in {"http", "https"}
                or not parsed_url.hostname
                or parsed_url.username
                or parsed_url.password
            ):
                return None

            addresses = socket.getaddrinfo(
                parsed_url.hostname,
                parsed_url.port or (443 if parsed_url.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
            if not addresses or any(
                not ipaddress.ip_address(address[4][0]).is_global
                for address in addresses
            ):
                return None

            with requests.get(
                current_url,
                timeout=10,
                stream=True,
                allow_redirects=False,
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("Location")
                    if location is None or redirect_count == MAX_IMAGE_REDIRECTS:
                        return None
                    current_url = urljoin(current_url, location)
                    continue
                if response.status_code != 200:
                    return None
                if int(response.headers.get("Content-Length", 0)) > MAX_IMAGE_SIZE:
                    return None
                content = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    content.extend(chunk)
                    if len(content) > MAX_IMAGE_SIZE:
                        return None
                break
        else:
            return None

        with Image.open(BytesIO(content)) as image:
            image_format = image.format
            image.verify()
        subtypes = {"JPEG": "jpeg", "PNG": "png", "GIF": "gif", "WEBP": "webp"}
        subtype = subtypes.get(image_format or "")
        if subtype is None:
            return None
        return bytes(content), subtype
    except (
        OSError,
        ValueError,
        requests.RequestException,
        UnidentifiedImageError,
    ):
        logger.warning("Unable to download reward image")
        return None


def download_image_as_data_uri(url: str) -> str | None:
    image = _download_image(url)
    if image is None:
        return None
    image_data, image_subtype = image
    encoded_image = base64.b64encode(image_data).decode("ascii")
    return f"data:image/{image_subtype};base64,{encoded_image}"


def send_email(
    to: str,
    subject: str,
    body: str,
    image_url: str | None = None,
) -> None:
    if not configuration.APP_SMTP_HOST or not to:
        logger.warning("Email not sent to %s: SMTP not configured or no address", to)
        return
    message = EmailMessage()
    message["From"] = configuration.APP_SMTP_FROM or configuration.APP_SMTP_USER
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    if image_url:
        image = _download_image(image_url)
        if image:
            image_data, image_subtype = image
            image_cid = make_msgid()
            html_body = (
                f"<html><body>{html.escape(body).replace(chr(10), '<br>')}"
                f'<br><img src="cid:{image_cid[1:-1]}" alt="Imagen del reward">'
                "</body></html>"
            )
            message.add_alternative(html_body, subtype="html")
            html_part = message.get_body(preferencelist=("html",))
            if html_part is not None:
                html_part.add_related(
                    image_data,
                    maintype="image",
                    subtype=image_subtype,
                    cid=image_cid,
                    disposition="inline",
                    filename=f"reward-image.{image_subtype}",
                )
    try:
        with smtplib.SMTP(
            configuration.APP_SMTP_HOST,
            configuration.APP_SMTP_PORT,
            timeout=30,
        ) as smtp:
            if configuration.APP_SMTP_STARTTLS:
                smtp.starttls()
            if configuration.APP_SMTP_USER:
                smtp.login(configuration.APP_SMTP_USER, configuration.APP_SMTP_PASSWORD)
            smtp.send_message(message)
    except Exception:
        logger.exception("Failed to send email to %s", to)
