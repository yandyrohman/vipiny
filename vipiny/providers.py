"""Cloud provider clients (DigitalOcean, Vultr) using only the standard library.

Every server Vipiny creates gets the tag ``vipiny`` and a random two-word name
(e.g. ``mawar-merah``); listing filters on the tag so other servers in the
account are never shown or touched.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

TAG = "vipiny"
USER_AGENT = "vipiny/0.1"

# DigitalOcean regions don't carry a country code in the API.
DO_REGION_COUNTRY = {
    "nyc": "US", "sfo": "US", "atl": "US", "ams": "NL", "sgp": "SG",
    "lon": "GB", "fra": "DE", "tor": "CA", "blr": "IN", "syd": "AU",
}


class ApiError(Exception):
    pass


class Region:
    def __init__(self, id, city, country):
        self.id = id
        self.city = city
        self.country = country


class Size:
    def __init__(self, id, vcpus, memory_mb, disk_gb, transfer_gb, monthly, hourly):
        self.id = id
        self.vcpus = vcpus
        self.memory_mb = memory_mb
        self.disk_gb = disk_gb
        self.transfer_gb = transfer_gb
        self.monthly = monthly
        self.hourly = hourly

    def _mem(self):
        mem = self.memory_mb / 1024
        return f"{mem:g} GB" if mem >= 1 else f"{self.memory_mb} MB"

    def short_label(self):
        return self._mem()

    def label(self):
        mem_s = self._mem()
        tr = self.transfer_gb / 1024
        tr_s = f"{tr:g} TB" if tr >= 1 else f"{self.transfer_gb:g} GB"
        return f"{self.vcpus} vCPU · {mem_s} RAM · {self.disk_gb} GB disk · {tr_s} transfer"


class Server:
    def __init__(self, provider, id, name, status, ip, region, size, created_at,
                 hourly=0.0, monthly=0.0):
        self.provider = provider
        self.id = str(id)
        self.name = name
        self.status = status  # "new" | "active" | other provider-specific value
        self.ip = ip
        self.region = region  # Region
        self.size = size      # size slug
        self.created_at = created_at  # ISO 8601
        self.hourly = hourly
        self.monthly = monthly

    @property
    def key(self):
        return f"{self.provider}-{self.id}"


class Provider:
    id = ""
    name = ""
    base = ""

    def __init__(self, token):
        self.token = token.strip()

    def _request(self, method, path, body=None, query=None):
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise ApiError(self._error_message(e)) from None
        except urllib.error.URLError as e:
            raise ApiError(f"{self.name}: tidak bisa terhubung ({e.reason})") from None
        return json.loads(raw) if raw else {}

    def _error_message(self, e):
        try:
            payload = json.loads(e.read() or b"{}")
        except ValueError:
            payload = {}
        msg = payload.get("message") or payload.get("error") or e.reason
        if e.code == 401:
            msg = "Token API tidak valid atau sudah dicabut"
        return f"{self.name}: {msg} (HTTP {e.code})"

    # Implemented by subclasses
    def account(self): ...
    def regions(self): ...
    def sizes(self, region_id): ...
    def ensure_ssh_key(self, public_key, label): ...
    def create_server(self, name, region_id, size_id, ssh_key_id): ...
    def get_server(self, server_id): ...
    def list_servers(self): ...
    def rename_server(self, server_id, name): ...
    def delete_server(self, server_id): ...


def _latest_ubuntu_lts(candidates):
    """candidates: list of (version_tuple, value). Pick the newest xx.04 with even year."""
    lts = [c for c in candidates if c[0][1] == 4 and c[0][0] % 2 == 0]
    if not lts:
        raise ApiError("Image Ubuntu LTS tidak ditemukan")
    return max(lts)[1]


class DigitalOcean(Provider):
    id = "digitalocean"
    name = "DigitalOcean"
    base = "https://api.digitalocean.com/v2"

    def account(self):
        acc = self._request("GET", "/account")["account"]
        return acc.get("email") or acc.get("uuid")

    def _region(self, r):
        slug = r["slug"]
        return Region(slug, r.get("name", slug), DO_REGION_COUNTRY.get(slug[:3], ""))

    def regions(self):
        data = self._request("GET", "/regions", query={"per_page": 200})["regions"]
        out = [self._region(r) for r in data if r.get("available")]
        return sorted(out, key=lambda r: (r.country, r.city))

    def sizes(self, region_id):
        data = self._request("GET", "/sizes", query={"per_page": 200})["sizes"]
        out = []
        for s in data:
            if not s.get("available") or region_id not in s.get("regions", []):
                continue
            # Basic shared-CPU droplets are plenty for a VPN.
            if not s["slug"].startswith("s-"):
                continue
            out.append(Size(s["slug"], s["vcpus"], s["memory"], s["disk"],
                            s.get("transfer", 0) * 1024, s["price_monthly"],
                            s["price_hourly"]))
        return sorted(out, key=lambda s: (s.monthly, s.id))

    def _image(self):
        data = self._request("GET", "/images", query={"type": "distribution", "per_page": 200})
        cands = []
        for img in data["images"]:
            m = re.fullmatch(r"ubuntu-(\d+)-(\d+)-x64", img.get("slug") or "")
            if m:
                cands.append(((int(m[1]), int(m[2])), img["slug"]))
        return _latest_ubuntu_lts(cands)

    def ensure_ssh_key(self, public_key, label):
        keys = self._request("GET", "/account/keys", query={"per_page": 200})["ssh_keys"]
        for k in keys:
            if k["public_key"].split()[:2] == public_key.split()[:2]:
                return str(k["id"])
        k = self._request("POST", "/account/keys",
                          {"name": label, "public_key": public_key})["ssh_key"]
        return str(k["id"])

    def _server(self, d):
        ip = ""
        for n in d.get("networks", {}).get("v4", []):
            if n.get("type") == "public":
                ip = n["ip_address"]
        size = d.get("size") or {}
        return Server(self.id, d["id"], d["name"], d["status"], ip,
                      self._region(d["region"]), d.get("size_slug", ""),
                      d.get("created_at", ""), size.get("price_hourly", 0),
                      size.get("price_monthly", 0))

    def create_server(self, name, region_id, size_id, ssh_key_id):
        body = {
            "name": name, "region": region_id, "size": size_id,
            "image": self._image(), "ssh_keys": [int(ssh_key_id)],
            "tags": [TAG], "ipv6": False, "monitoring": False,
        }
        return self._server(self._request("POST", "/droplets", body)["droplet"])

    def get_server(self, server_id):
        return self._server(self._request("GET", f"/droplets/{server_id}")["droplet"])

    def list_servers(self):
        data = self._request("GET", "/droplets", query={"tag_name": TAG, "per_page": 200})
        return [self._server(d) for d in data["droplets"] if TAG in (d.get("tags") or [])]

    def rename_server(self, server_id, name):
        self._request("POST", f"/droplets/{server_id}/actions", {"type": "rename", "name": name})

    def delete_server(self, server_id):
        self._request("DELETE", f"/droplets/{server_id}")


class Vultr(Provider):
    id = "vultr"
    name = "Vultr"
    base = "https://api.vultr.com/v2"

    def __init__(self, token):
        super().__init__(token)
        self._regions = None

    def account(self):
        acc = self._request("GET", "/account")["account"]
        return acc.get("email") or acc.get("name")

    def _region_map(self):
        if self._regions is None:
            data = self._request("GET", "/regions", query={"per_page": 500})["regions"]
            self._regions = {r["id"]: Region(r["id"], r["city"], r.get("country", ""))
                             for r in data}
        return self._regions

    def regions(self):
        return sorted(self._region_map().values(), key=lambda r: (r.country, r.city))

    def sizes(self, region_id):
        avail = self._request("GET", f"/regions/{region_id}/availability",
                              query={"type": "vc2"}).get("available_plans", [])
        data = self._request("GET", "/plans", query={"type": "vc2", "per_page": 500})["plans"]
        out = []
        for p in data:
            # "-v6" plans are IPv6-only, which a VPN endpoint can't use here.
            if p["id"] not in avail or p["id"].endswith("-v6"):
                continue
            monthly = float(p["monthly_cost"])
            hourly = float(p.get("hourly_cost") or monthly / 730)
            out.append(Size(p["id"], p["vcpu_count"], p["ram"], p["disk"],
                            p.get("bandwidth", 0), monthly, hourly))
        return sorted(out, key=lambda s: (s.monthly, s.id))

    def _os_id(self):
        data = self._request("GET", "/os", query={"per_page": 500})["os"]
        cands = []
        for o in data:
            m = re.fullmatch(r"Ubuntu (\d+)\.(\d+)(?: LTS)? x64", o.get("name", ""))
            if m:
                cands.append(((int(m[1]), int(m[2])), o["id"]))
        return _latest_ubuntu_lts(cands)

    def ensure_ssh_key(self, public_key, label):
        keys = self._request("GET", "/ssh-keys", query={"per_page": 500})["ssh_keys"]
        for k in keys:
            if k["ssh_key"].split()[:2] == public_key.split()[:2]:
                return k["id"]
        return self._request("POST", "/ssh-keys",
                             {"name": label, "ssh_key": public_key})["ssh_key"]["id"]

    def _server(self, d):
        status = d["status"]
        if status == "active" and d.get("server_status") != "ok":
            status = "booting"
        ip = d.get("main_ip", "")
        if ip == "0.0.0.0":
            ip = ""
        region = self._region_map().get(d["region"]) or Region(d["region"], d["region"], "")
        return Server(self.id, d["id"], d["label"], status, ip, region, d["plan"],
                      d.get("date_created", ""))

    def _with_price(self, servers):
        if not servers:
            return servers
        plans = {p["id"]: p for p in self._request(
            "GET", "/plans", query={"per_page": 500})["plans"]}
        for s in servers:
            p = plans.get(s.size)
            if p:
                s.monthly = float(p["monthly_cost"])
                s.hourly = float(p.get("hourly_cost") or s.monthly / 730)
        return servers

    def create_server(self, name, region_id, size_id, ssh_key_id):
        body = {
            "region": region_id, "plan": size_id, "os_id": self._os_id(),
            "label": name, "hostname": name, "sshkey_id": [ssh_key_id],
            "tags": [TAG], "backups": "disabled", "enable_ipv6": False,
        }
        return self._server(self._request("POST", "/instances", body)["instance"])

    def get_server(self, server_id):
        return self._with_price([self._server(
            self._request("GET", f"/instances/{server_id}")["instance"])])[0]

    def list_servers(self):
        data = self._request("GET", "/instances", query={"tag": TAG, "per_page": 500})
        return self._with_price([self._server(d) for d in data["instances"]
                                 if TAG in (d.get("tags") or [])])

    def rename_server(self, server_id, name):
        self._request("PATCH", f"/instances/{server_id}", {"label": name})

    def delete_server(self, server_id):
        self._request("DELETE", f"/instances/{server_id}")


PROVIDERS = {cls.id: cls for cls in (DigitalOcean, Vultr)}
