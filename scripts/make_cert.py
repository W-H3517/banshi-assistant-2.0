"""生成 HTTPS 用的自签名证书（配合 python -m backend --https）。

用法（项目根目录）：
  uv run --locked python scripts/make_cert.py --ip 10.1.80.49
  uv run --locked python scripts/make_cert.py --ip 10.1.80.49 --ip 192.168.1.20   多个 IP
证书写到 data/app/certs/server.crt 和 server.key，已有的会被覆盖；生成后重启后端生效。
证书里总是包含 localhost 和 127.0.0.1，本机访问也不报地址不符。
有效期 825 天（苹果设备接受的上限）；电脑 IP 变了或快到期时重新运行即可。
自签名证书没有机构担保，浏览器每次都会提示“连接不是私密连接”，点“继续访问”即可，加密不受影响。
"""

import argparse
import ipaddress
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.stdout.reconfigure(encoding="utf-8")

from backend.config import Settings
from backend.preflight import cert_paths

VALID_DAYS = 825


def make_cert(ips):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"办事助手 {ips[0]}")])
    now = datetime.now(timezone.utc)
    addresses = [ipaddress.ip_address(ip) for ip in dict.fromkeys([*ips, "127.0.0.1"])]
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName(
            [x509.DNSName("localhost"), *map(x509.IPAddress, addresses)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    return cert.public_bytes(serialization.Encoding.PEM), key_pem, cert.not_valid_after_utc


def main():
    parser = argparse.ArgumentParser(description="生成 HTTPS 自签名证书")
    parser.add_argument("--ip", action="append", required=True,
                        help="同事访问用的本机 IP，可写多次")
    args = parser.parse_args()
    cert_file, key_file = cert_paths(Settings.load().data_dir)
    cert_pem, key_pem, expires = make_cert(args.ip)
    cert_file.parent.mkdir(parents=True, exist_ok=True)
    cert_file.write_bytes(cert_pem)
    key_file.write_bytes(key_pem)
    print(f"已生成 {cert_file} 和 {key_file}，包含 {'、'.join(args.ip)}，"
          f"{expires.astimezone():%Y-%m-%d} 到期。重启后端（加 --https）后生效。")
    print("server.key 是私钥，不要发给别人或上传到网上。")


if __name__ == "__main__":
    main()
