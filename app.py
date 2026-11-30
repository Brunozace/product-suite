"""Dearwork local helper. Start with python app.py."""

import argparse
import json
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import uuid
import webbrowser
from urllib.request import urlopen
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit
from book_pdf import render_pdf
from providers import (
    HOSTS,
    DEFAULT_MODEL,
    OPENAI_MODELS,
    PROVIDER,
    ProviderError,
    amount,
    quote_job,
    require,
    run_job,
    test,
)

from research import quote_batch, run_batch
from workflow import changed, completed, prepare
from discovery import quote_discovery, run_discovery
from page_builder import quality, quote_pages, run_pages, store_page
from product_pages import infer
from page_press import pdf_pages, png
from live_book import quote_book, run_book

ROOT = Path(__file__).resolve().parent
PUBLIC = (ROOT / "public").resolve()
TRACKS = {
    "Ebook",
    "Course",
    "Coaching",
    "Airbnb Photos",
    "Ad Remakes",
    "YouTube Shorts",
}
DEFAULTS = {
    "cap": 10.0,
    "robotCap": 1.0,
    "model": DEFAULT_MODEL,
    "fable": "",
    "company": "",
    "name": "",
    "business": "",
    "address": "",
}


COVER_FIELDS=("coverId","coverPrompt","coverState","coverVersion","coverIdea")

def current_cover(track):
    owner=track.get("coverIdea") or track.get("book",{}).get("title")
    return not owner or owner==track.get("title")

def save_current_plan(track, report):
    old=track["results"].get("build-3")
    if old and old!=report and 3 in track.get("staleSteps",[]):
        history=track.setdefault("previousPlans",[])
        if old not in history:history.append(old)
    track["results"]["build-3"]=report
    track["planBuyer"]=track.get("buyer","")

class Workspace:
    def __init__(self, folder):
        self.folder = folder
        self.file = folder / "workspace.json"
        self.db = json.loads(self.file.read_text("utf8")) if self.file.exists() else {}
        self.db.setdefault("keys", {})
        self.db.setdefault("tracks", {})
        self.db["config"] = {**DEFAULTS, **self.db.get("config", {})}
        self.db["config"].pop("creditPrice", None)
        # Retired provider keys stay private and are never reused as OpenAI keys.
        if str(self.db["config"]["model"]).startswith("claude-"):
            self.db["config"]["model"] = DEFAULT_MODEL
        for track in self.db["tracks"].values():
            overrides = track.get("models", {})
            for step, model in list(overrides.items()):
                if str(model).startswith("claude-"):
                    del overrides[step]
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.tickets = {}
        self.reserved = 0.0
        self.events = []
        self.runs = 0
        self.secured = False
        self.polling = {}

    def persist(self):
        if not self.secured:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "nt":
                # Resolve the current SID without relying on translated account names.
                import csv

                account = subprocess.check_output(
                    ["whoami", "/user", "/fo", "csv", "/nh"], text=True
                )
                sid = next(csv.reader([account.strip()]))[1]
                subprocess.run(
                    [
                        "icacls",
                        str(self.folder),
                        "/inheritance:r",
                        "/grant:r",
                        f"*{sid}:(OI)(CI)F",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                )
            else:
                os.chmod(self.folder, 0o700)
            self.secured = True
        tmp = self.folder / ("write-" + uuid.uuid4().hex)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as file:
                json.dump(self.db, file, ensure_ascii=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, self.file)
        finally:
            tmp.unlink(missing_ok=True)

    def print_review(self, name, track):
        book=track.get("book",{})
        if "pages" not in book:
            return None
        review=quality(book)
        cover=self.folder/(name+"-cover.jpg")
        if current_cover(track) and track.get("coverVersion"):
            try:
                if not cover.is_file():raise ValueError("Missing cover file")
                from PIL import Image
                with Image.open(cover) as image:image.verify()
            except (ValueError,OSError,ImportError):
                review.update(ready=False,coverError="Saved artwork is unavailable. Check the Higgsfield cover job.")
        for key,job in book.get("artwork",{}).items():
            file=job.get("file")
            if file and (not re.fullmatch(r"illustration-[0-9a-f]{64}[.]jpg",file) or not (self.folder/file).is_file()):
                review["issues"].setdefault(key,[]).append("Check the Higgsfield job to restore the saved illustration.")
                review["ready"]=False
        review["illustrations"]+=sum(bool(j.get("file")) for j in book.get("artwork",{}).values())
        return review

    def public_track(self, name, track):
        info={k:v for k,v in track.items() if k not in ("previousBook","previousPlans","archivedCovers")}
        review=self.print_review(name,track)
        steps=completed(track)
        if review and not review["ready"]:steps[4]=False
        stale=set(track.get("staleSteps",[]))
        for field in ("results","notes","research"):
            info[field]={k:v for k,v in track.get(field,{}).items() if k not in {f"build-{i}" for i in stale}}
        if 2 in stale:
            info.pop("buyer",None)
            if track.get("needsBuyerScores") is False and track.get("results",{}).get("build-2"):
                info["results"]["build-2"]=track["results"]["build-2"]
        if 5 in stale and track.get("voiceResearchCurrent"):
            info["research"]["build-5"]=track.get("research",{}).get("build-5",{})
        if 3 in stale:info.pop("planBuyer",None)
        if 4 in stale:
            info.pop("book",None)
            review=None
        if 5 in stale:
            for field in ("voiceOriginal","voiceReport","voiceApplied"):info.pop(field,None)
        if not current_cover(track):
            for field in COVER_FIELDS:info.pop(field,None)
        return {**info,"suggestedSubtype":infer(info),"pageQuality":review,"completedSteps":steps}

    def status(self):
        keys = {
            n: {
                "mask": "••••••••" + v["key"][-4:] if len(v["key"]) > 8 else "••••••••",
                "status": v["status"],
            }
            for n, v in self.db["keys"].items()
            if n in HOSTS
        }
        return {
            "keys": keys,
            "config": self.db["config"],
            "tracks": {name:self.public_track(name,t) for name,t in self.db["tracks"].items()},
            "polling": list(self.polling),
            "reserved": self.reserved,
            "events": self.events[:30],
            "runs": self.runs,
        }

    def check_budget(self,cost,cfg):
        available=round(max(0,cfg["cap"]-self.reserved),8)
        require(cost<=available,
                f"Dearwork session cap: ${available:.4f} available of ${cfg['cap']:.2f}; "
                f"${self.reserved:.4f} already reserved. This action needs ${cost:.4f}. Review the session limit in Settings.")

    def dispatch(self, route, p):
        keys, cfg = self.db["keys"], self.db["config"]
        if route == "status":
            return self.status()
        if route in ("key", "test"):
            n = p["name"]
            require(
                n in HOSTS, "Unknown provider."
            )
            self.tickets.clear()
            if route == "key":
                if p.get("remove"):
                    keys.pop(n, None)
                else:
                    k = str(p["key"]).strip()
                    sc = str(p.get("secret", "")).strip()
                    require(
                        0 < len(k) < 8192 and "\n" not in k and "\r" not in k,
                        "Paste a valid key.",
                    )
                    if n == "Higgsfield" and sc:
                        require(
                            sc and "\n" not in sc and "\r" not in sc,
                            "Add the secret as well.",
                        )
                    keys[n] = {"key": k, "secret": sc, "status": "Saved, not tested"}
            else:
                require(n in keys, "Add your " + n + " key first. It opens below.")
                try:
                    test(keys, n)
                except ProviderError as err:
                    if err.status in (401, 403):
                        keys[n]["status"] = "Key did not work"
                        self.persist()
                    raise
                keys[n]["status"] = "Connected"
            self.persist()
            return {"ok": True}
        if route == "config":
            new = {k: p[k] for k in DEFAULTS if k in p}
            for k in ["cap", "robotCap"]:
                if k in new:
                    new[k] = amount(new[k], 0.01, 10000)
            if "model" in new:
                require(
                    new["model"] in (*OPENAI_MODELS, "fable"),
                    "Choose a supported writing model.",
                )
            cfg.update(new)
            self.tickets.clear()
            self.persist()
            return {"ok": True}
        if route == "run":
            require(p.get("confirmed") is True, "Confirm the reviewed action first.")
            item = self.tickets.pop(str(p.get("ticket")), None)
            require(
                item and item[0] >= time.monotonic(),
                "Confirmation expired or was already used. Review the action again.",
            )
            p = item[1]
        require(
            p.get("track") in TRACKS
            and re.fullmatch(
                r"(build|outreach|launch|work|clients|paid)-[0-6]",
                str(p.get("step", "")),
            ),
            "Choose a valid track and step.",
        )
        track = self.db["tracks"].setdefault(p["track"], {"results": {}, "notes": {}})
        if route in ("pollstart", "pollstop", "poll"):
            key = p["track"]
            require(track.get("campaignId"), "Create a campaign first.")
            if route == "pollstop":
                self.polling.pop(key, None)
                return {"ok": True}
            if route == "pollstart":
                require(
                    p.get("confirmed") is True, "Confirm read-only reply checks first."
                )
                self.polling[key] = 0
                return {"ok": True}
            require(key in self.polling, "Reply checks are off.")
            require(
                time.monotonic() - self.polling[key] >= 55, "Wait for the next minute."
            )
            self.polling[key] = time.monotonic()
            value = run_job({"op": "replies"}, track, cfg, keys, self.persist)
            self.persist()
            return value
        if route == "applyvoice":
            require(p["step"] == "build-5" and all(completed(track)[:6]), "Review the current creator analysis first.")
            book = track["book"]
            text = book["units"].get("0", "")
            original = track.get("voiceOriginal", "")
            parts = re.split(r"^##\s+Adapted excerpt\s*$", track.get("voiceReport", ""), maxsplit=1, flags=re.I | re.M)
            structured=book.get("pages",{}).get("0")
            if structured:
                text=next((b["value"] for b in structured["blocks"] if b["type"]=="paragraph"),"")
            require(original and text.startswith(original) and len(parts) == 2 and parts[1].strip()
                    and not track.get("voiceApplied"), "Review a fresh adaptation for the current opening.")
            book.setdefault("originalUnits", {}).setdefault("0", text)
            adapted=parts[1].strip() + text[len(original):]
            if structured:
                revised=json.loads(json.dumps(structured))
                next(b for b in revised["blocks"] if b["type"]=="paragraph")["value"]=adapted
                store_page(book,"0",revised)
            else:
                book["units"]["0"] = adapted
            track["voiceApplied"] = True
            changed(track, 5)
            self.tickets.clear()
            self.persist()
            return {"ok": True}
        if route == "editpage":
            book=track.get("book",{});key=str(p.get("unit"))
            require(p["step"]=="build-4" and key in book.get("pages",{}), "Choose a saved page.")
            require(p.get("original")==book["pages"][key], "This page changed. Refresh it before editing.")
            store_page(book,key,p.get("page"))
            track["staleSteps"]=sorted(set(track.get("staleSteps",[])) | {5,6})
            self.tickets.clear()
            self.persist()
            return {"ok":True}
        if route == "editunit":
            require("pages" not in track.get("book",{}),"Edit this product in the page reader.")
            book = track.get("book", {})
            key = str(p["unit"])
            require(key in book.get("units", {}), "Choose a built unit.")
            if p.get("undo"):
                require(key in book.get("originalUnits", {}), "No saved edit to undo.")
                book["units"][key] = book["originalUnits"].pop(key)
            else:
                book.setdefault("originalUnits", {}).setdefault(key, book["units"][key])
                book["units"][key] = str(p["text"])[:60000]
            track["staleSteps"] = sorted(set(track.get("staleSteps", [])) | {5, 6})
            self.tickets.clear()
            self.persist()
            return {"ok": True}
        if route == "stepmodel":
            model = p.get("model", "")
            require(
                model in (*OPENAI_MODELS, "fable", ""),
                "Choose a supported writing model.",
            )
            overrides = track.setdefault("models", {})
            if model:
                overrides[p["step"]] = model
            else:
                overrides.pop(p["step"], None)
            self.tickets.clear()
            self.persist()
            return {"ok": True}
        if route == "savedraft":
            require(not track.get("campaignId"), "Edit a created campaign in Instantly.")
            track["mailDraft"] = {k: str(p.get(k, ""))[:20000] for k in ("sender", "subject", "body", "followSubject", "followBody")}
            self.persist()
            return {"ok": True}
        if route == "offerprice":
            require(p["step"] == "build-6", "Open Ready to sell to set the price.")
            track["price"] = amount(p["price"])
            self.persist()
            return {"ok": True}
        if route == "pickcreator":
            profiles = track.get("research", {}).get("outreach-0", {}).get("Creators", {}).get("rows", [])
            require(p["step"] == "outreach-0" and p.get("creator") and
                    any(r.get("username") == p["creator"] for r in profiles), "Choose a researched profile.")
            if track.get("voiceHandle") and track["voiceHandle"].lower() != p["creator"].lower():
                track["staleSteps"] = sorted(set(track.get("staleSteps", [])) | {5, 6})
                self.tickets.clear()
            if track.get("creator") != p["creator"]:
                track["voiceResearchCurrent"]=False
            track["creator"] = p["creator"]
            track["creatorProfile"] = next(r for r in profiles if r.get("username") == p["creator"])
            self.persist()
            return {"ok": True}
        if route == "pickbuyer":
            buyer = p.get("buyer")
            require(p["step"] == "build-2" and isinstance(buyer, str) and buyer
                    and buyer in track["results"].get("build-2", "").replace("**", "").replace("__", ""),
                    "Choose a group from the saved buyer analysis.")
            if p.get("guided"):
                require(completed(track)[1] and not track.get("needsBuyerScores"), "Score the current market research first.")
            if buyer != track.get("buyer") or 2 in track.get("staleSteps", []):
                changed(track, 2)
            track["buyer"] = buyer
            self.tickets.clear()
            self.persist()
            return {"ok": True}
        if route == "saveplan":
            require(p["step"]=="build-3" and all(completed(track)[:3]),"Choose an idea, research its market and select a buyer first.")
            require(p.get("buyer")==track.get("buyer") and p.get("title")==track.get("title"),"Refresh the current idea and buyer before saving.")
            report=str(p.get("report","")).strip()
            require(report and len(report)<=60000 and re.search(r"^1[.)]\s+.+",report,re.M),"Include a numbered outline in the plan.")
            save_current_plan(track,report)
            changed(track,3)
            self.tickets.clear()
            self.persist()
            return {"ok":True}
        if route == "note":
            if p["step"]=="build-0" and track.get("coverId") and not track.get("coverIdea"):
                track["coverIdea"]=track.get("book",{}).get("title") or track.get("title")
            if p["step"] == "build-0" and "ideaIndex" in p:
                ideas = track.get("ideas", [])
                index = p["ideaIndex"]
                require(type(index) is int and 0 <= index < len(ideas)
                        and ideas[index]["title"] == p.get("title"),
                        "Refresh the idea list and choose again.")
                idea = ideas[index]
                if track["notes"].get("build-0") != idea["title"]:
                    changed(track, 0)
                    track["needsBuyerScores"] = True
                    self.tickets.clear()
                track["title"] = track["notes"]["build-0"] = idea["title"]
                track["results"]["build-0"] = "\n".join(
                    [idea["title"], idea["reason"], *(src["url"] for src in idea["sources"])]
                )
                self.persist()
                return {"ok": True}
            if p["step"] == "build-0" and (str(p["notes"]) != track["notes"].get("build-0") or p.get("title") != track.get("title")):
                changed(track, 0)
                track["needsBuyerScores"] = True
                self.tickets.clear()
            track["notes"][p["step"]] = str(p["notes"])
            track["results"][p["step"]] = str(p["notes"])
            track["title"] = str(p.get("title", ""))
            self.persist()
            return {"ok": True}
        if route == "quote":
            require(
                p.get("op") in {*PROVIDER, "batch", "book", "discover"},
                "Choose a supported action.",
            )
            if p.get("guided") and p["step"].startswith("build-"):
                prepare(p, track)
            if p.get("guided") and "pages" in track.get("book",{}) and (p["step"] in ("build-5","build-6") or p["step"].startswith("launch-")) and p["op"]!="hide":
                require(self.print_review(p["track"],track)["ready"], "Resolve the printable product review first.")
            if p.get("op") == "campaign":
                require(p.get("title"), "Enter a campaign product or service name.")
                require(
                    not any(
                        t.get("sender", "").lower() == p.get("sender", "").lower()
                        and t.get("campaignId")
                        for k, t in self.db["tracks"].items()
                        if k != p["track"]
                    ),
                    "Use a dedicated sending inbox for this track.",
                )
            if p.get("guided") and p["step"].startswith("launch-") and p["op"] in ("hidden","publish","write","batch"):
                require(all(completed(track)), "Finish Ready to sell for the current product before preparing its launch.")
                if p["op"] == "write":
                    p["instruction"] += "\nBuyer: " + track.get("buyer","") + "\nSaved offer: " + track["results"]["build-6"][:4000]
            if p["op"] == "write" and p["step"] == "build-3" and track.get("buyer"):
                p["instruction"] += "\nDesign this plan specifically for the selected buyer: " + track["buyer"]
            if p["op"] == "write" and p["step"] == "build-5":
                research = track.get("research", {}).get("build-5", {})
                handle = p["notes"].strip().lstrip("@").lower()
                posts = research.get("Recent reels", {}).get("rows", [])
                require(posts and handle == track.get("voiceHandle", track.get("notes", {}).get("build-5", "")).lstrip("@").lower(),
                        "Read public posts for this handle before analyzing the voice.")
                opening = track.get("book", {}).get("units", {}).get("0", "")
                structured=track.get("book",{}).get("pages",{}).get("0")
                if structured:
                    opening=next((b["value"] for b in structured["blocks"] if b["type"]=="paragraph"),"")
                excerpt = opening[:1600]
                if len(opening) > len(excerpt):
                    boundary = max(excerpt.rfind("\n\n"), excerpt.rfind(". ") + 1)
                    if boundary > 0:
                        excerpt = excerpt[:boundary]
                p["original"] = excerpt
                excerpts = [{"caption": str(r.get("caption", ""))[:450], "url": r.get("url")} for r in posts[:15]]
                p["instruction"] = ("Analyze only the following creator posts. Give sections for voice traits, "
                    "recurring phrases, audience needs and topic counts. Link observations to supplied posts. "
                    "Use a final heading '## Adapted excerpt' for a sample revision of the supplied original, "
                    "preserving factual claims and citations. If no original exists, omit the sample. "
                    "Never invent personal experiences or endorsements. Posts: " + json.dumps(excerpts) +
                    " Original: " + p["original"])
            if p["op"] == "write" and p["step"] == "build-6":
                book = track.get("book", {})
                offer = {
                    "buyer": track.get("buyer"),
                    "price_usd": track.get("price"),
                    "completed_units": [book["titles"][int(i)] for i in book.get("units", {})],
                    "sample": book.get("units", {}).get("0", "")[:1200],
                    "plan": track.get("results", {}).get("build-3", "")[:2500],
                }
                p["instruction"] += (" Use the product details below. Distinguish planned material from finished "
                                     "deliverables and use the saved price when present. " + json.dumps(offer))
            if p["op"] == "write" and p["step"] in ("outreach-3", "clients-1"):
                p["instruction"] += (" Return a JSON object containing nonempty strings subject, body, followSubject and followBody. "
                                     "Use a neutral greeting. No fictitious recipient details, signature or address. "
                                     "This is a draft for review. The sender footer is appended separately.")
            if p["op"]=="coverStatus":
                require(current_cover(track),"That cover job belongs to an earlier idea.")
            remaining=round(max(0,cfg["cap"]-self.reserved), 8)
            if p["op"]=="batch":
                cost,description=quote_batch(p,track,cfg,keys,remaining=remaining)
            else:
                estimate={"book":quote_pages if p.get("subtype") and p["track"]=="Ebook" else quote_book,
                          "discover":quote_discovery}.get(p["op"],quote_job)
                context={k:v for k,v in track.items() if k not in COVER_FIELDS} if p["op"]=="cover" and not current_cover(track) else track
                cost,description=estimate(p,context,cfg,keys)
            self.check_budget(cost,cfg)
            self.tickets = {
                k: v
                for k, v in self.tickets.items()
                if v[0] >= time.monotonic() and v[1]["track"] != p["track"]
            }
            ticket = secrets.token_urlsafe(24)
            p["cost"] = cost
            p["id"] = str(uuid.uuid4())
            self.tickets[ticket] = (time.monotonic() + 180, p)
            return {
                "ticket": ticket,
                "description": description,
                "price": f"Estimated {p['creditEstimate']:g} Instantly credits" if "creditEstimate" in p else f"USD {cost:.4f} reserved"
                if cost
                else "$0 additional API fee · your plan applies",
            }
        require(route == "run", "Unknown local action.")
        cost = p["cost"]
        self.check_budget(cost,cfg)
        if p["op"] == "robot":
            require(cost <= cfg["robotCap"], "The run exceeds your robot cap.")
        # Keep the full reservation on ambiguous failures and consume each ticket once.
        self.reserved = round(self.reserved + cost, 4)
        self.runs += 1
        self.tickets = {
            k: v for k, v in self.tickets.items() if v[1]["track"] != p["track"]
        }
        if track.get("coverId") and not track.get("coverIdea"):
            track["coverIdea"]=track.get("book",{}).get("title") or track.get("title")
        if p["op"]=="cover" and not current_cover(track):
            from hashlib import sha256
            from shutil import copyfile
            old={k:track[k] for k in COVER_FIELDS if k in track}
            path=self.folder/(p["track"]+"-cover.jpg")
            if path.is_file():
                name="cover-"+sha256(path.read_bytes()).hexdigest()+".jpg"
                copyfile(path,self.folder/name);old["file"]=name
            track.setdefault("archivedCovers",[]).append(old)
            for field in COVER_FIELDS:track.pop(field,None)
        try:
            result = (
                {"batch": run_batch, "book": run_pages if "pageJobs" in p else run_book, "discover": run_discovery}.get(p["op"], run_job)
            )(p, track, cfg, keys, self.persist)
            if "artJobs" in p:
                from book_art import build_art
                build_art(p["artJobs"],track["book"],keys,self.folder,self.persist)
                track["book"]["autoArtPending"]=False
                self.persist()
        finally:
            if "artJobs" in p:
                # Jobs never submitted cannot incur a provider charge.
                unused=sum(task["price"] for task in p["artJobs"] if not task.get("attempted"))
                self.reserved=round(max(0,self.reserved-unused),4)
        output = (
            result
            if isinstance(result, str)
            else json.dumps(result, indent=2, ensure_ascii=False)
        )
        if p["op"]=="cover":track["coverIdea"]=track.get("title")
        if p["op"]=="pageArtStatus":
            from cover_art import save_cover
            import hashlib
            job=track["book"]["artwork"][str(p["pageIndex"])]
            status=result.get("status","unknown")
            if status=="completed" and (job.get("savedId")!=job["id"] or not (self.folder/job.get("file","")).is_file()):
                images=result.get("images") or []
                require(images,"The provider has not returned an illustration yet. Check this job again.")
                filename="illustration-"+hashlib.sha256(job["id"].encode()).hexdigest()+".jpg"
                save_cover(images[0]["url"],self.folder/filename,interior=True)
                job.update(file=filename,savedId=job["id"])
            job["status"]=status
        if p["op"] == "coverStatus":
            track["coverState"] = result.get("status", "unknown")
            if track["coverState"] == "completed":
                from cover_art import save_cover
                images = result.get("images") or []
                require(images, "Higgsfield completed without returning a cover image.")
                save_cover(images[0]["url"], self.folder / (p["track"] + "-cover.jpg"))
                track["coverVersion"] = track["coverId"]
        if p["op"] == "write" and p["step"] in ("outreach-3", "clients-1"):
            try:
                draft = json.loads(output.strip().removeprefix("```json").removesuffix("```").strip())
            except ValueError:
                draft = None
            require(isinstance(draft, dict) and all(isinstance(draft.get(k), str) and draft[k].strip()
                    for k in ("subject", "body", "followSubject", "followBody")), "Incomplete email draft. Your saved emails are unchanged.")
            if p["step"] == "outreach-3":
                alternatives = draft.get("alternatives")
                require(isinstance(alternatives, list) and len(alternatives) == 2 and all(
                    isinstance(version, dict) and all(isinstance(version.get(k), str) and version[k].strip()
                    for k in ("subject", "body", "followSubject", "followBody")) for version in alternatives),
                    "OpenAI returned an incomplete set of versions. Your previous draft is still available.")
                output = json.dumps(draft, ensure_ascii=False)
            track["mailDraft"] = {**{k: draft[k] for k in ("subject","body","followSubject","followBody")}, "sender": p.get("sender", "")}
        if p["op"] not in ("discover", "cover", "coverStatus","pageArt","pageArtStatus"):
            if p["op"] == "write" and p["step"] == "build-5":
                track.update(voiceReport=output, voiceOriginal=p["original"], voiceApplied=False)
            if p["op"] == "write" and p["step"] == "build-3":
                save_current_plan(track,output)
            track["results"][p["step"]] = output[:300000]
            track["notes"][p["step"]] = p.get("notes", "")
            if p.get("title"):
                track["title"] = p["title"]
        if p["step"].startswith("build-"):
            index = int(p["step"].split("-")[1])
            if index == 1 and p["op"] == "batch":
                changed(track, 1)
                track["needsBuyerScores"] = True
            if index == 2 and p["op"] == "write":
                track["needsBuyerScores"] = False
                track["staleSteps"] = sorted(set(track.get("staleSteps", [])) | set(range(2, 7)))
            if (index in (3, 5, 6) and p["op"] == "write") or (index == 4 and p["op"] == "book"):
                changed(track, index)
            if index == 5 and p["op"] == "batch":
                track["voiceResearchCurrent"]=True
                track["staleSteps"] = sorted(set(track.get("staleSteps", [])) | {5, 6})
        message = ""
        if p["op"]=="batch":
            failed=sum(row.get("status")=="Failed" for row in result.values())
            if failed:
                message=f"{failed} of {len(result)} research sources failed. Review the source errors and retry individually where available."
        event_title="Research needs review" if message else p["op"].capitalize()+" complete"
        self.events.insert(
            0,
            [
                "check",
                event_title,
                p["track"],
                time.strftime("%H:%M"),
            ],
        )
        self.persist()
        return {"ok": True, **({"message":message} if message else {})}


class LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        if os.name == "nt":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    server_version = "Dearwork"

    def log_message(self, *args):
        pass

    def response(self, code, body, content_type="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, post=False):
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            return False
        origin = self.headers.get("Origin")
        site = self.headers.get("Sec-Fetch-Site")
        return site not in ("cross-site", "same-site") and (
            origin == "http://" + host if post else origin in (None, "http://" + host)
        )

    def do_GET(self):
        if not self.allowed():
            return self.response(403, {"error": "Open the local workspace."})
        p = unquote(urlsplit(self.path).path)
        if p=="/document/Ebook/progress":
            book=self.server.workspace.db["tracks"].get("Ebook",{}).get("book",{})
            return self.response(200,{"saved":len(book.get("pages",{})),"total":len(book.get("slots",[])), "artPending":book.get("autoArtPending",False),"interiors":sum(bool(j.get("file")) for j in book.get("artwork",{}).values())})
        if p.startswith("/document/"):
            match=re.fullmatch(r"/document/Ebook/(final.pdf|[0-9]+[.]png)",p)
            if not match:return self.response(404,{"error":"Unknown page."})
            ws=self.server.workspace
            track=ws.db["tracks"].get("Ebook",{});book=track.get("book",{})
            if 4 in track.get("staleSteps",[]):return self.response(409,{"error":"Build from the current product plan first."})
            if not book.get("pages"):return self.response(404,{"error":"Build the product first."})
            try:
                cover=ws.folder/"Ebook-cover.jpg"
                art=cover.read_bytes() if current_cover(track) and track.get("coverVersion") and cover.is_file() else None
                if current_cover(track) and track.get("coverVersion") and not art:raise ValueError("Saved cover image is missing. Check the cover job.")
                if not art and book.get("frontArt",{}).get("file"):
                    filename=book["frontArt"]["file"]
                    require(re.fullmatch(r"illustration-[0-9a-f]{64}[.]jpg",filename),"Invalid saved cover.")
                    art=(ws.folder/filename).read_bytes()
                images={}
                for key,job in book.get("artwork",{}).items():
                    if match[1]!="final.pdf" and match[1]!=str(int(key)+1)+".png":continue
                    filename=job.get("file")
                    if filename:
                        require(re.fullmatch(r"illustration-[0-9a-f]{64}[.]jpg",filename),"Invalid saved illustration.")
                        images[key]=(ws.folder/filename).read_bytes()
                if match[1]=="final.pdf":
                    require(4 not in track.get("staleSteps",[]) and quality(book)["ready"],"Resolve the page review before export.")
                    return self.response(200,pdf_pages(book,art,illustrations=images),"application/pdf")
                index=int(match[1].split(".")[0])
                require(index==0 or str(index-1) in book["pages"],"Page has not been generated.")
                return self.response(200,png(pdf_pages(book,art,only=index,illustrations=images)),"image/png")
            except (ValueError,OSError,KeyError,ImportError) as err:
                return self.response(400,{"error":str(err)})
        if p.startswith("/covers/"):
            track = p.removeprefix("/covers/")
            if track in TRACKS:
                cover = self.server.workspace.folder / (track + "-cover.jpg")
                if cover.is_file():
                    return self.response(200, cover.read_bytes(), "image/jpeg")
            return self.response(404, {"error":"No saved cover."})
        if p == "/health":
            return self.response(200, {"ok": True, "application": "Dearwork"})
        if p == "/api/session":
            return self.response(200, {"token": self.server.workspace.token})
        path = (PUBLIC / (p.lstrip("/") or "index.html")).resolve()
        if PUBLIC not in path.parents or not path.is_file():
            return self.response(404, {"error": "File not found."})
        self.response(
            200,
            path.read_bytes(),
            mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        )

    def do_POST(self):
        if (
            not self.allowed(True)
            or self.headers.get("Content-Type", "").split(";")[0] != "application/json"
        ):
            return self.response(403, {"error": "Open the local workspace."})
        try:
            n = int(self.headers.get("Content-Length", 0))
            require(0 < n <= 1000000, "Request size is outside the limit.")
            p = json.loads(self.rfile.read(n))
            require(isinstance(p, dict), "Expected a JSON object.")
            if (
                self.path == "/api/pdf"
                and self.headers.get("X-Product-Export") == "book"
            ):
                track = p.get("coverTrack")
                cover = self.server.workspace.folder / (track + "-cover.jpg") if track in TRACKS else None
                return self.response(200, render_pdf(p, cover.read_bytes() if cover and cover.is_file() else None), "application/pdf")
            ws = self.server.workspace
            if not secrets.compare_digest(
                self.headers.get("X-Product-Session", ""), ws.token
            ):
                return self.response(403, {"error": "Refresh this local page."})
            with ws.lock:
                result = ws.dispatch(self.path.removeprefix("/api/"), p)
            self.response(200, result)
        except (ValueError, TypeError, KeyError, IndexError) as err:
            self.response(
                400,
                {
                    "error": str(err)
                    if isinstance(err, ValueError)
                    else "Incomplete input or unexpected provider response. The last successful result is preserved."
                },
            )
        except Exception:
            self.response(
                500,
                {
                    "error": "The helper could not complete the action. Check local file permissions and your provider dashboard."
                },
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share")
        / "ProductSuite",
    )
    args = parser.parse_args()
    try:
        server = LocalServer(("127.0.0.1", args.port), Handler)
    except OSError:
        url = f"http://127.0.0.1:{args.port}"
        try:
            with urlopen(url + "/health", timeout=2) as response:
                existing = json.load(response).get("application") == "Dearwork"
        except Exception:
            existing = False
        if not existing:
            parser.exit(
                1, f"Port {args.port} is busy. Start with --port {args.port + 1}.\n"
            )
        print("Dearwork is already running at " + url)
        if not args.no_browser:
            webbrowser.open(url)
        return
    server.workspace = Workspace(args.data_dir)
    url = f"http://127.0.0.1:{server.server_port}"
    print("Dearwork is running at " + url, flush=True)
    if not args.no_browser:
        threading.Timer(0.35, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
