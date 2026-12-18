
import base64
import json
import logging
import os

from pathlib import Path
from email.message import EmailMessage as MIMEEmailMessage

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


class GmailAPIEmailBackend(BaseEmailBackend):

    def send_messages(self, email_messages):
        if not email_messages:
            return 0

        try:
            # Render uses the environment variable.
            # Local development uses the existing token.json file.
            if os.getenv("RENDER"):
                token_json = os.environ["GMAIL_TOKEN_JSON"]
                token_data = json.loads(token_json)
            else:
                token_path = Path(settings.BASE_DIR) / "token.json"

                if not token_path.exists():
                    raise FileNotFoundError(
                        f"Gmail OAuth token not found: {token_path}"
                    )

                with open(token_path, "r", encoding="utf-8") as token_file:
                    token_data = json.load(token_file)

            credentials = Credentials.from_authorized_user_info(
                token_data,
                scopes=[GMAIL_SEND_SCOPE],
            )

            # Refresh expired access tokens when possible.
            if credentials.expired and credentials.refresh_token:
                credentials.refresh(Request())

                # Save refreshed credentials locally.
                if not os.getenv("RENDER"):
                    with open(token_path, "w", encoding="utf-8") as token_file:
                        token_file.write(credentials.to_json())

            if not credentials.valid:
                raise ValueError(
                    "Gmail OAuth credentials are invalid or expired."
                )

            service = build(
                "gmail",
                "v1",
                credentials=credentials,
                cache_discovery=False,
            )

            sent_count = 0

            for message in email_messages:
                mime_message = MIMEEmailMessage()

                mime_message["To"] = ", ".join(message.to or [])
                mime_message["From"] = message.from_email
                mime_message["Subject"] = message.subject

                if message.cc:
                    mime_message["Cc"] = ", ".join(message.cc)

                if message.reply_to:
                    mime_message["Reply-To"] = ", ".join(message.reply_to)

                mime_message.set_content(message.body or "")

                # Attach invoice and receipt PDFs.
                for attachment in message.attachments:
                    if isinstance(attachment, tuple):
                        filename, content, mimetype = attachment
                    else:
                        filename = attachment.get_filename()
                        content = attachment.get_content()
                        mimetype = attachment.get_content_type()

                    maintype, subtype = mimetype.split("/", 1)

                    mime_message.add_attachment(
                        content,
                        maintype=maintype,
                        subtype=subtype,
                        filename=filename,
                    )

                encoded_message = base64.urlsafe_b64encode(
                    mime_message.as_bytes()
                ).decode()

                service.users().messages().send(
                    userId="me",
                    body={"raw": encoded_message},
                ).execute()

                sent_count += 1

            return sent_count

        except Exception:
            logger.exception("Gmail API email delivery failed")

            if not self.fail_silently:
                raise

            return 0
