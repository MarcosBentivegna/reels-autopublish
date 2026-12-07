"""Client for Buffer's GraphQL API (api.buffer.com/graphql).

Field and enum names were checked against the live schema with introspection,
and every behaviour noted below was seen on real calls, not taken from docs.
The notes matter: several of them are places where the API accepts a request
and then does something other than what the schema suggests.

Why Buffer and not Metricool for daily posting: on the plan tested, Metricool
capped publications at 20 per month, far below one reel a day on three
networks. Metricool stays useful for read-only analytics.
"""
from __future__ import annotations

import base64
import csv
import datetime
import http.client
import json
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

from .config import Config

GRAPHQL_URL = "https://api.buffer.com/graphql"
UPLOAD_URL = "https://uploads.buffer.com/uploads"
SINGLE_UPLOAD_LIMIT = 100 * 1024**2
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi", ".webm"}

Transport = Callable[[str, dict, str], dict]


class BufferError(RuntimeError):
    pass


class ReelPublishError(BufferError):
    def __init__(self, network: str, results: dict, pending: tuple[str, ...], cause: BufferError):
        super().__init__(f"{network}: {cause}")
        self.network = network
        self.results = results
        self.pending = pending


class _NoUploadRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_transport(query: str, variables: dict, token: str) -> dict:
    body = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


class BufferClient:
    def __init__(self, cfg: Config, transport: Transport = _http_transport, token: str | None = None):
        self.cfg = cfg
        self._transport = transport
        self._token = token

    @property
    def token(self) -> str:
        if self._token is None:
            self._token = self.cfg.buffer_token.read_text(encoding="utf-8").strip()
        return self._token

    def query(self, query: str, variables: dict | None = None) -> dict:
        token = self.token
        try:
            result = self._transport(query, variables or {}, token)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise BufferError(f"Buffer GraphQL returned HTTP {exc.code}") from exc
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise BufferError(f"Could not read Buffer's GraphQL response: {exc}") from exc
        if not isinstance(result, dict):
            raise BufferError("Buffer returned an invalid GraphQL response")
        if result.get("errors"):
            raise BufferError(f"Buffer API error: {result['errors']}")
        if not isinstance(result.get("data"), dict):
            raise BufferError("Buffer returned no GraphQL data")
        return result["data"]

    # -- account -----------------------------------------------------------

    def organization_id(self) -> str:
        data = self.query("query { account { organizations { id name } } }")
        organizations = (data.get("account") or {}).get("organizations") or []
        if not organizations:
            raise BufferError("No Buffer organization found for this API key")
        return organizations[0]["id"]

    def list_channels(self, organization_id: str | None = None) -> list[dict]:
        data = self.query(
            "query($orgId: OrganizationId!) { "
            "channels(input: {organizationId: $orgId}) { id service displayName } }",
            {"orgId": organization_id or self.organization_id()},
        )
        return data["channels"]

    def save_channels(self) -> dict:
        """Writes {service: channel_id} to channels.json. Channel ids are
        stable per connected account, so this runs once, not before every
        post. Preflight re-checks them against the live account."""
        channels = {c["service"]: c["id"] for c in self.list_channels()}
        self.cfg.buffer_channels.parent.mkdir(parents=True, exist_ok=True)
        self.cfg.buffer_channels.write_text(json.dumps(channels, indent=2) + "\n", encoding="utf-8")
        return channels

    def load_channels(self) -> dict:
        try:
            channels = json.loads(self.cfg.buffer_channels.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BufferError(f"Cannot load channels.json. Run `reels-autopublish buffer-channels`: {exc}") from exc
        if not isinstance(channels, dict):
            raise BufferError("Invalid channels.json. Run `reels-autopublish buffer-channels`.")
        return channels

    def upload_video(self, path: Path, organization_id: str | None = None) -> str:
        """Stream a local video to Buffer and return its reusable asset ID."""
        if path.suffix.lower() not in VIDEO_SUFFIXES:
            raise BufferError(f"Unsupported video format: {path.name}")
        if not path.is_file():
            raise BufferError(f"Video file not found: {path}")

        with path.open("rb") as video:
            size = os.fstat(video.fileno()).st_size
            if not 0 < size <= SINGLE_UPLOAD_LIMIT:
                raise BufferError("Buffer upload requires a non-empty video of up to 100 MiB")
            metadata = {"filename": path.name, "organizationId": organization_id or self.organization_id()}
            encoded = ",".join(f"{key} {base64.b64encode(value.encode()).decode()}" for key, value in metadata.items())
            req = urllib.request.Request(
                UPLOAD_URL,
                data=video,
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Tus-Resumable": "1.0.0",
                    "Content-Type": "application/offset+octet-stream",
                    "Content-Length": str(size),
                    "Upload-Length": str(size),
                    "Upload-Metadata": encoded,
                },
                method="POST",
            )
            opener = urllib.request.build_opener(_NoUploadRedirect())
            try:
                with opener.open(req, timeout=180) as response:
                    asset = json.load(response)
            except urllib.error.HTTPError as exc:
                exc.close()
                detail = " (check the API key's assets:write scope and organization)" if exc.code == 403 else ""
                raise BufferError(f"Buffer upload returned HTTP {exc.code}{detail}") from exc
            except (OSError, http.client.HTTPException, ValueError) as exc:
                raise BufferError(f"Could not complete Buffer upload: {exc}") from exc

        if not isinstance(asset, dict) or asset.get("status") != "ready" or not asset.get("id"):
            raise BufferError("Buffer upload did not return a ready asset ID")
        return asset["id"]

    # -- posts -------------------------------------------------------------

    def create_post(
        self,
        channel_id: str,
        text: str,
        assets: list[dict],
        metadata: dict | None = None,
        due_at: str | None = None,
        save_to_draft: bool = False,
    ) -> dict:
        """assets: [{"image": {"url": ...}}] or [{"video": {"url": ...}}].
        due_at: ISO 8601 UTC; without it the post goes out now (shareNow).

        save_to_draft=True lands the post as a draft that is never sent,
        whatever mode or due_at say. Use it to try any new post shape before
        trusting it with real publishing, then remove it with delete_post.
        """
        input_obj: dict = {
            "channelId": channel_id,
            "text": text,
            "assets": assets,
            "mode": "customScheduled" if due_at else "shareNow",
            "schedulingType": "automatic",
            "needsApproval": False,
        }
        if due_at:
            input_obj["dueAt"] = due_at
        if metadata:
            input_obj["metadata"] = metadata
        if save_to_draft:
            input_obj["saveToDraft"] = True
        data = self.query(
            "mutation($input: CreatePostInput!) { createPost(input: $input) { __typename "
            "... on PostActionSuccess { post { id text dueAt } } "
            "... on MutationError { message } } }",
            {"input": input_obj},
        )
        return _unwrap(data.get("createPost"), "createPost")

    def edit_post(
        self, post_id: str, due_at: str, text: str, assets: list[dict], metadata: dict | None = None
    ) -> dict:
        """Reschedules an existing post.

        Two traps, both seen on live calls:
        1. Although EditPostInput marks text/assets/metadata as optional,
           Buffer validates the edit as a whole new post. A dueAt-only edit of
           an Instagram post fails with "Instagram posts require at least one
           image or video". Send the same text/assets/metadata as the create.
        2. Without an explicit `mode`, the call returns PostActionSuccess and
           bumps updatedAt, but dueAt does not change. `mode` is always sent.

        Never try this against a post that is really queued: a test edit with
        a placeholder caption that is not reverted goes live as is. Create a
        draft with save_to_draft=True, edit that, then delete it.
        """
        input_obj = {"id": post_id, "dueAt": due_at, "mode": "customScheduled", "text": text, "assets": assets}
        if metadata:
            input_obj["metadata"] = metadata
        data = self.query(
            "mutation($input: EditPostInput!) { editPost(input: $input) { __typename "
            "... on PostActionSuccess { post { id text dueAt } } "
            "... on MutationError { message } } }",
            {"input": input_obj},
        )
        return _unwrap(data.get("editPost"), "editPost")

    def delete_post(self, post_id: str) -> None:
        data = self.query(
            "mutation($input: DeletePostInput!) { deletePost(input: $input) { __typename } }",
            {"input": {"id": post_id}},
        )
        if data["deletePost"]["__typename"] != "DeletePostSuccess":
            raise BufferError(f"deletePost failed: {data['deletePost']}")

    # -- high level ----------------------------------------------------------

    def publish_reel(
        self,
        text: str,
        video_url: str | None,
        youtube_title: str,
        tiktok_title: str,
        due_at: str | None = None,
        thumbnail_offset_ms: int | None = None,
        save_to_draft: bool = False,
        video_name: str | None = None,
        networks: tuple[str, ...] = ("instagram", "tiktok", "youtube"),
        *,
        asset_id: str | None = None,
    ) -> dict:
        """Create one post per channel with a public video URL or a Buffer asset ID.

        Cover frame: `VideoAssetInput.thumbnailUrl` is valid in the schema but
        rejected at runtime ("social networks do not accept custom video
        thumbnail images"). The working option is `metadata.thumbnailOffset`,
        and only for Instagram and TikTok, so the YouTube asset goes without
        it. The YouTube metadata explicitly selects Shorts.
        """
        if bool(video_url) == bool(asset_id):
            raise BufferError("Provide exactly one video URL or Buffer asset ID")
        channels = self.load_channels()
        source = {"id": asset_id} if asset_id else {"url": video_url}
        plain = {"video": source}
        with_cover = {"video": source.copy()}
        if thumbnail_offset_ms is not None:
            with_cover["video"]["metadata"] = {"thumbnailOffset": thumbnail_offset_ms}

        per_network = {
            "instagram": ([with_cover], {"instagram": {"type": "reel", "shouldShareToFeed": True}}),
            "tiktok": ([with_cover], {"tiktok": {"title": tiktok_title}}),
            # categoryId became mandatory server side at some point; "22" is
            # YouTube's own "People & Blogs" id, configurable per account.
            "youtube": (
                [plain],
                {"youtube": {"type": "short", "title": youtube_title, "privacy": "public", "madeForKids": False,
                             "categoryId": self.cfg.youtube_category_id}},
            ),
        }
        if not networks or len(set(networks)) != len(networks):
            raise BufferError("Select one or more distinct networks")
        for network in networks:
            if network not in per_network:
                raise BufferError(f"Unsupported network: {network}")
            if not isinstance(channels.get(network), str) or not channels[network].strip():
                raise BufferError(f"No Buffer channel saved for {network}. Run `reels-autopublish buffer-channels`.")

        results: dict = {}
        try:
            for index, network in enumerate(networks):
                assets, metadata = per_network[network]
                try:
                    results[network] = self.create_post(
                        channels[network], text, assets, metadata=metadata, due_at=due_at, save_to_draft=save_to_draft
                    )
                except BufferError as exc:
                    raise ReelPublishError(network, results, networks[index + 1:], exc) from exc
        finally:
            if results and video_name and not save_to_draft:
                self.log_publish(video_name, due_at, results)
        return results

    def publish_carousel(
        self,
        text: str,
        image_urls: list[str],
        tiktok_title: str,
        due_at: str | None = None,
        save_to_draft: bool = False,
    ) -> dict:
        """Instagram and TikTok photo carousel. Instagram has no "carousel"
        type in Buffer ("Instagram does not support the 'carousel' post
        type"): it is type "post" with several image assets."""
        channels = self.load_channels()
        assets = [{"image": {"url": u}} for u in image_urls]
        return {
            "instagram": self.create_post(
                channels["instagram"], text, assets,
                metadata={"instagram": {"type": "post", "shouldShareToFeed": True}},
                due_at=due_at, save_to_draft=save_to_draft,
            ),
            "tiktok": self.create_post(
                channels["tiktok"], text, assets,
                metadata={"tiktok": {"title": tiktok_title}},
                due_at=due_at, save_to_draft=save_to_draft,
            ),
        }

    def log_publish(self, video_name: str, due_at: str | None, results: dict) -> None:
        """Appends video -> scheduled time -> post ids to publish_log.csv.

        Buffer never returns Instagram's final permalink, so due_at is the
        join key to match each local file with its reel in the analytics
        export later (e.g. to measure reach per music track). Never raises: a
        logging failure must not lose a post that is already scheduled.
        """
        try:
            path = self.cfg.publish_log
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.exists()
            with open(path, "a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if is_new:
                    writer.writerow(["date", "video", "due_at_utc", "ig_post_id", "tk_post_id", "yt_post_id"])
                writer.writerow([
                    datetime.date.today().isoformat(), video_name, due_at or "",
                    (results.get("instagram") or {}).get("id", ""),
                    (results.get("tiktok") or {}).get("id", ""),
                    (results.get("youtube") or {}).get("id", ""),
                ])
        except Exception as exc:  # noqa: BLE001 -- logging is best effort
            print(f"[warn] could not write {self.cfg.publish_log}: {exc}", file=sys.stderr)


def _unwrap(result: dict | None, op: str) -> dict:
    if not isinstance(result, dict) or not result.get("__typename"):
        raise BufferError(f"Buffer returned no result for {op}")
    if result["__typename"] != "PostActionSuccess":
        raise BufferError(f"{op} failed ({result['__typename']}): {result.get('message')}")
    post = result.get("post")
    if not isinstance(post, dict) or not post.get("id"):
        raise BufferError(f"Buffer returned no post ID for {op}")
    return post
