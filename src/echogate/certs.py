"""Tạo chứng chỉ HTTPS cho máy này: python -m echogate.certs [tên hoặc IP thêm...]

Sinh một CA riêng, ký chứng chỉ cho cổng rồi bỏ luôn khoá của CA, không ghi ra đâu cả. Nhờ vậy
máy tin CA này thì cũng chỉ tin đúng một chứng chỉ, không ai dùng CA để giả trang web khác được.
"""

import argparse
import ipaddress
import os
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import DEFAULT_TLS_CERT, DEFAULT_TLS_KEY, ConfigError, load_config

CA_FILE = "certs/echogate-ca.crt"
_DAYS = 825  # Mức dài nhất mà các hệ điều hành của Apple còn chấp nhận.
_RENEW_BEFORE = timedelta(days=30)


def _alt_names(names: list[str]):
    from cryptography import x509

    result = []
    for name in dict.fromkeys(["localhost", "127.0.0.1", "::1", *names]):
        try:
            address = ipaddress.ip_address(name)
        except ValueError:
            result.append(x509.DNSName(name.lower()))
        else:
            if not address.is_unspecified:  # 0.0.0.0 là "mọi địa chỉ", không phải tên để gọi tới.
                result.append(x509.IPAddress(address))
    return result


def still_good(folder: Path, names: list[str]) -> bool:
    from cryptography import x509

    if not all((folder / name).is_file() for name in (DEFAULT_TLS_KEY, CA_FILE)):
        return False
    try:
        cert = x509.load_pem_x509_certificate((folder / DEFAULT_TLS_CERT).read_bytes())
        ca = x509.load_pem_x509_certificate((folder / CA_FILE).read_bytes())
        cert.verify_directly_issued_by(ca)
        covered = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except Exception:  # Thiếu file, file hỏng hoặc không cùng một lần tạo: làm lại là xong.
        return False
    return cert.not_valid_after_utc - datetime.now(UTC) > _RENEW_BEFORE and set(
        _alt_names(names)
    ) <= set(covered)


def create(folder: Path, names: list[str]) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = datetime.now(UTC)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"EchoGate local CA {now:%Y-%m-%d %H:%M:%S}")]
    )

    def build(subject: x509.Name, public_key, *, is_ca: bool) -> x509.CertificateBuilder:
        usage = dict.fromkeys(
            (
                "content_commitment", "key_encipherment", "data_encipherment", "key_agreement",
                "encipher_only", "decipher_only",
            ),
            False,
        )  # fmt: skip
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            # Lùi một ngày phòng khi đồng hồ các máy lệch nhau.
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=_DAYS - 1))
            .add_extension(
                x509.BasicConstraints(ca=is_ca, path_length=0 if is_ca else None), critical=True
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=not is_ca, key_cert_sign=is_ca, crl_sign=is_ca, **usage
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
        )

    ca = build(ca_name, ca_key.public_key(), is_ca=True).sign(ca_key, hashes.SHA256())
    cert = (
        build(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EchoGate")]),
            key.public_key(),
            is_ca=False,
        )
        .add_extension(x509.SubjectAlternativeName(_alt_names(names)), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    pem = serialization.Encoding.PEM
    key_path = folder / DEFAULT_TLS_KEY
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.unlink(missing_ok=True)  # Để file mới chắc chắn có quyền 0600.
    with open(os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(
            key.private_bytes(
                pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
    (folder / DEFAULT_TLS_CERT).write_bytes(cert.public_bytes(pem))
    (folder / CA_FILE).write_bytes(ca.public_bytes(pem))


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m echogate.certs")
    parser.add_argument("names", nargs="*", help="tên máy hoặc IP khác mà ứng dụng dùng để gọi")
    parser.add_argument("-c", "--config", default="echogate.toml", help="file cấu hình TOML")
    args = parser.parse_args()
    names = args.names
    try:
        names = [load_config(args.config).host, *names]
    except FileNotFoundError:
        pass
    except (OSError, tomllib.TOMLDecodeError, ConfigError) as exc:
        parser.error(f"không đọc được cấu hình {args.config}: {exc}")
    try:
        if still_good(Path(), names):
            print(f"Chứng chỉ trong {Path(DEFAULT_TLS_CERT).parent} còn dùng được, giữ nguyên.")
            return
        create(Path(), names)
    except ModuleNotFoundError:
        sys.exit('Thiếu thư viện cryptography, hãy chạy: pip install "cryptography>=43"')
    print(f"Đã tạo {DEFAULT_TLS_CERT}, {DEFAULT_TLS_KEY} và {CA_FILE}, dùng được {_DAYS - 1} ngày.")


if __name__ == "__main__":
    main()
