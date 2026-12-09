import base64
import hashlib
import logging
import os
import subprocess
import time

from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA
from Crypto.Signature import PKCS1_PSS

DefaultPath = "/etc/pwnagotchi/"


class KeyPair(object):
    MAX_GENERATION_ATTEMPTS = 3

    def __init__(self, path=DefaultPath, view=None):
        self.path = path
        self.priv_path = os.path.join(path, "id_rsa")
        self.priv_key = None
        self.pub_path = "%s.pub" % self.priv_path
        self.pub_key = None
        self.fingerprint_path = os.path.join(path, "fingerprint")
        self._view = view

        if not os.path.exists(self.path):
            os.makedirs(self.path)

        generation_attempts = 0
        while True:
            # Generate new RSA keys if at least one key file is missing
            if not os.path.exists(self.priv_path) or not os.path.exists(self.pub_path):
                generation_attempts += 1
                if generation_attempts > self.MAX_GENERATION_ATTEMPTS:
                    raise RuntimeError("could not generate RSA keys in %s after %d attempts"
                                       % (self.path, self.MAX_GENERATION_ATTEMPTS))
                if self._view and hasattr(self._view, 'on_keys_generation'):
                    self._view.on_keys_generation()

                logging.info("Generating new RSA keys at %s ...", self.priv_path)
                try:
                    subprocess.run(
                        ["pwngrid", "-generate", "-keys", self.path],
                        check=True,
                        capture_output=True,
                        text=True,
                        timeout=120
                    )
                except subprocess.CalledProcessError as cpe:
                    logging.error("Failed to generate keys via pwngrid: %s", cpe.stderr)
                    self._cleanup_partial_keys()
                    time.sleep(2 * generation_attempts)
                    continue
                except (FileNotFoundError, subprocess.TimeoutExpired) as e:
                    # retrying cannot fix a missing binary; fail loudly instead of spinning
                    raise RuntimeError("pwngrid key generation unavailable: %s" % e)

            # Load and validate existing keys
            try:
                with open(self.priv_path, "r", encoding="utf-8") as fp:
                    self.priv_key = RSA.importKey(fp.read())

                with open(self.pub_path, "r", encoding="utf-8") as fp:
                    self.pub_key = RSA.importKey(fp.read())

                self.pub_key_pem = self.pub_key.exportKey('PEM').decode("ascii")

                # Ensure compatibility with Go-based pwngrid PEM parser
                if 'RSA PUBLIC KEY' not in self.pub_key_pem:
                    self.pub_key_pem = self.pub_key_pem.replace('PUBLIC KEY', 'RSA PUBLIC KEY')

                pem_ascii = self.pub_key_pem.encode("ascii")
                self.pub_key_pem_b64 = base64.b64encode(pem_ascii).decode("ascii")
                self.fingerprint = hashlib.sha256(pem_ascii).hexdigest()

            except (ValueError, TypeError, IndexError) as e:
                # The key material itself is invalid. Keep a copy instead of
                # destroying it: the identity is what opwngrid knows us by.
                logging.error("Corrupted RSA key (%s), moving it aside and regenerating ...", e)
                self._quarantine_keys()
                continue
            except OSError as e:
                # A read error says nothing about the keys (I/O hiccup, EMFILE,
                # permissions). Never delete anything because of it.
                raise RuntimeError("cannot read RSA keys in %s: %s" % (self.path, e))

            # The fingerprint file is only a cache of a value derived above, so
            # a failed write (read-only / full SD card) must not touch the keys.
            try:
                tmp_fingerprint_path = f"{self.fingerprint_path}.tmp"
                with open(tmp_fingerprint_path, "w", encoding="utf-8") as fp:
                    fp.write(self.fingerprint)
                os.replace(tmp_fingerprint_path, self.fingerprint_path)
            except OSError as e:
                logging.warning("Could not write %s: %s", self.fingerprint_path, e)

            # Keys loaded and verified successfully
            break

        # Trigger UI update safely outside the key generation/validation loop
        if self._view and hasattr(self._view, 'on_starting'):
            try:
                self._view.on_starting()
            except Exception as e:
                logging.error("Error updating view state on startup: %s", e)

    def _cleanup_partial_keys(self):
        """Remove half-written files left behind by a failed key generation."""
        for p in (self.priv_path, self.pub_path, f"{self.fingerprint_path}.tmp"):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError as e:
                logging.warning("Could not remove file %s: %s", p, e)

    def _quarantine_keys(self):
        """Rename invalid key files to *.corrupt-<time> so nothing is lost."""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for p in (self.priv_path, self.pub_path, self.fingerprint_path):
            try:
                if os.path.exists(p):
                    os.replace(p, "%s.corrupt-%s" % (p, stamp))
            except OSError as e:
                logging.warning("Could not move aside %s: %s", p, e)

    def sign(self, message):
        """Sign a message using the private RSA key with PKCS1_PSS padding."""
        hasher = SHA256.new(message.encode("ascii"))
        signer = PKCS1_PSS.new(self.priv_key, saltLen=16)
        signature = signer.sign(hasher)
        signature_b64 = base64.b64encode(signature).decode("ascii")
        return signature, signature_b64
