import discord
from discord.ext import commands
import onnxruntime as ort
import numpy as np
from PIL import Image
import aiohttp
import io
import json
import urllib.request
import os
import asyncio
import copy
import functools
import concurrent.futures
import queue
import re
import socket
import time
from collections import defaultdict
from pathlib import Path

from database import db
from functions import (
    get_users_hunting,
    get_users_collecting,
    get_users_reserved,
    get_users_type_ping,
    get_users_region_ping,
    get_server_spawn_settings,
    is_only_ping_enabled,
    update_and_check_incense,
    parse_incense_footer,
    warm_ping_caches,
)

POKETWO_BOT_ID = 716390085896962058
# Cap in-flight spawn HTTP so command replies can cut in. Discord's global
# bucket is still ~50 req/s, so 400 names take the same wall time; we just
# do not enqueue all 400 POSTs ahead of m!ev / other commands.
SPAWN_SEND_CONCURRENCY = 24
INFERENCE_WORKERS = 16
MODEL_PATH = "pokemon_halloween_int8.onnx"
STUDENT_MODEL_PATH = "pokemon_thanksgiving_int8.onnx"
STUDENT_CLASS_PATH = "thanksgiving_class.json"
MODEL_BASE_URL = "https://huggingface.co/veduxd/pokemon_model/resolve/main"
IMG_SIZE = 224
CONF_THRESHOLD = 0.30  # 30%
RECOG_PATH = Path("recog.json")
TYPE_CHANNELS_PATH = Path("type_channels.json")


MIN_ONNX_BYTES = 1_000_000
EXPECTED_ONNX_SIZES = {
    MODEL_PATH: 10_977_025,
    STUDENT_MODEL_PATH: 9_324_617,
}


def is_onnx_file(path: str) -> bool:
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    expected = EXPECTED_ONNX_SIZES.get(os.path.basename(path))
    if expected is not None and size != expected:
        return False
    if size < MIN_ONNX_BYTES:
        return False
    with open(path, "rb") as file:
        head = file.read(64)
    if b"onnx" not in head:
        return False
    if head[:1] in (b"<", b"{") or head.startswith(b"version https://git-lfs"):
        return False
    return True


def download_model_file(path: str):
    url = f"{MODEL_BASE_URL}/{path}?download=true"
    print(f"Downloading {path}...")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "MimiBot/1.0"},
    )
    tmp_path = f"{path}.part"
    try:
        with urllib.request.urlopen(request, timeout=120) as response, open(
            tmp_path, "wb"
        ) as out:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    if not is_onnx_file(path):
        raise RuntimeError(
            f"Downloaded {path} is not a valid ONNX file "
            f"({os.path.getsize(path) if os.path.exists(path) else 0} bytes, "
            f"expected {EXPECTED_ONNX_SIZES.get(os.path.basename(path), MIN_ONNX_BYTES)}). "
            f"Check {url}"
        )
    print(f"{path} downloaded ({os.path.getsize(path)} bytes).")


def ensure_model_file(path: str):
    if is_onnx_file(path):
        return
    if os.path.exists(path):
        print(f"Replacing invalid {path} ({os.path.getsize(path)} bytes)...")
        os.remove(path)
    download_model_file(path)


ensure_model_file(MODEL_PATH)
ensure_model_file(STUDENT_MODEL_PATH)


def preprocess_image(img: Image.Image):
    img = img.resize((IMG_SIZE, IMG_SIZE))
    arr = np.array(img).astype(np.float32) / 255.0
    arr = (arr - 0.5) / 0.5
    arr = arr.transpose(2, 0, 1)  # HWC -> CHW
    return arr[np.newaxis, :]  # add batch dim


def run_inference(session, tensor_np):
    outputs = session.run(None, {"input": tensor_np})
    logits = outputs[0][0]
    exp = np.exp(logits - np.max(logits))
    probs = exp / exp.sum()
    return probs


def run_full_inference(session, img_bytes):
    """
    Decode -> preprocess -> inference, all inside ONE executor call.

    This must run entirely off the event loop. Splitting decode/preprocess
    (PIL + numpy, both blocking/CPU-bound) onto the event loop while only
    offloading session.run() was the bug that let one spawn's image
    processing stall the whole bot's Discord gateway heartbeat and every
    other spawn's download while it ran.
    """
    preprocess_start = time.perf_counter()

    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    tensor_np = preprocess_image(img)

    preprocess_ms = (time.perf_counter() - preprocess_start) * 1000

    inference_start = time.perf_counter()

    probs = run_inference(session, tensor_np)

    inference_ms = (time.perf_counter() - inference_start) * 1000

    return probs, preprocess_ms, inference_ms


def run_full_inference_from_pool(session_pool, img_bytes):
    session = session_pool.get()
    try:
        return run_full_inference(session, img_bytes)
    finally:
        session_pool.put(session)


def run_dual_inference_from_pools(session_pool, student_pool, img_bytes):
    preprocess_start = time.perf_counter()
    img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    tensor_np = preprocess_image(img)
    preprocess_ms = (time.perf_counter() - preprocess_start) * 1000

    inference_start = time.perf_counter()
    main_session = session_pool.get()
    try:
        main_probs = run_inference(main_session, tensor_np)
    finally:
        session_pool.put(main_session)

    student_probs = None
    if student_pool is not None:
        student_session = student_pool.get()
        try:
            student_probs = run_inference(student_session, tensor_np)
        finally:
            student_pool.put(student_session)
    inference_ms = (time.perf_counter() - inference_start) * 1000

    return main_probs, student_probs, preprocess_ms, inference_ms


def load_idx_to_name(path: str, output_size: int = 0):
    with open(path, "r", encoding="utf-8") as file:
        idx_map = json.load(file)
    max_idx = max((int(idx) for idx in idx_map.values()), default=-1)
    size = max(max_idx + 1, int(output_size) if output_size else 0, len(idx_map))
    idx_to_name = [None] * size
    for name, idx in idx_map.items():
        mapped_idx = int(idx)
        if mapped_idx >= len(idx_to_name):
            idx_to_name.extend([None] * (mapped_idx + 1 - len(idx_to_name)))
        idx_to_name[mapped_idx] = name
    return idx_to_name


def session_output_classes(session) -> int:
    shape = session.get_outputs()[0].shape
    if not shape:
        return 0
    try:
        return int(shape[-1])
    except (TypeError, ValueError):
        return 0


def top_prediction(probs, idx_to_name):
    top_idx = int(np.argmax(probs))
    confidence = float(probs[top_idx])
    if top_idx < 0 or top_idx >= len(idx_to_name):
        return None, 0.0
    name = idx_to_name[top_idx]
    if not name:
        return None, 0.0
    return name, confidence


def choose_prediction(main_probs, student_probs, idx_to_name, student_idx_to_name):
    main_name, main_conf = top_prediction(main_probs, idx_to_name)
    if student_probs is None:
        return main_name, main_conf
    student_name, student_conf = top_prediction(student_probs, student_idx_to_name)
    if (
        student_name
        and student_conf >= CONF_THRESHOLD
        and (main_name is None or student_conf >= main_conf)
    ):
        return student_name, student_conf
    if main_name:
        return main_name, main_conf
    return student_name, student_conf


def create_onnx_session(model_path: str):
    session_options = ort.SessionOptions()
    session_options.graph_optimization_level = (
        ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    )
    session_options.intra_op_num_threads = 1
    session_options.inter_op_num_threads = 1
    return ort.InferenceSession(
        model_path,
        sess_options=session_options,
        providers=["CPUExecutionProvider"],
    )


class SpawnPredictor(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self.type_channels_lock = asyncio.Lock()
        self.bot.loop.create_task(self.ensure_db_connected())
        self.timing_stats = {
            "inference": {"min": None, "max": None, "sum": 0.0, "count": 0},
            "response": {"min": None, "max": None, "sum": 0.0, "count": 0},
        }

        json_start = time.perf_counter()

        first_main_session = create_onnx_session(MODEL_PATH)
        first_student_session = create_onnx_session(STUDENT_MODEL_PATH)
        main_output_classes = session_output_classes(first_main_session)
        student_output_classes = session_output_classes(first_student_session)

        # class.json is name -> index for the main halloween model.
        # thanksgiving_class.json is name -> index for pokemon_thanksgiving_int8.onnx.
        self.idx_to_name = load_idx_to_name("class.json", main_output_classes)
        self.student_idx_to_name = load_idx_to_name(
            STUDENT_CLASS_PATH,
            student_output_classes,
        )
        student_named = sum(1 for name in self.student_idx_to_name if name)
        if student_output_classes and student_named < student_output_classes:
            print(
                f"⚠️ {STUDENT_CLASS_PATH} maps {student_named} names but "
                f"{STUDENT_MODEL_PATH} outputs {student_output_classes} classes. "
                "Unmapped thanksgiving predictions will fall back to the halloween model."
            )

        # Load typing.json
        with open("typing.json", "r", encoding="utf-8") as f:
            self.typing_data = json.load(f)

        # Load region.json
        with open("region.json", "r", encoding="utf-8") as f:
            self.region_data = json.load(f)

        # Load rare.json
        with open("rare.json", "r", encoding="utf-8") as f:
            self.rare_data = json.load(f)

        # Load regional.json
        with open("regional.json", "r", encoding="utf-8") as f:
            self.regional_data = json.load(f)

        # Load eeveelutions_paradox.json
        with open("eeveelutions_paradox.json", "r", encoding="utf-8") as f:
            self.eeveelutions_paradox_data = json.load(f)

        # Load gigantamax.json
        with open("gigantamax.json", "r", encoding="utf-8") as f:
            self.gigantamax_data = json.load(f)

        self.json_load_ms = (time.perf_counter() - json_start) * 1000

        csv_files = [
            name for name in os.listdir(".")
            if name.lower().endswith(".csv")
        ]
        if csv_files:
            import csv as csv_module

            csv_start = time.perf_counter()
            for csv_name in csv_files:
                with open(csv_name, "r", encoding="utf-8", newline="") as f:
                    list(csv_module.reader(f))
            self.csv_load_ms = (time.perf_counter() - csv_start) * 1000
        else:
            self.csv_load_ms = None

        # Precompute normalized name lookups for robust matching.
        self.rare_lookup = {
            group: {self.normalize_name(n) for n in names}
            for group, names in self.rare_data.items()
        }

        self.regional_lookup = {
            group: {self.normalize_name(n) for n in names}
            for group, names in self.regional_data.items()
        }

        self.eeveelutions_paradox_lookup = {
            group: {self.normalize_name(n) for n in names}
            for group, names in self.eeveelutions_paradox_data.items()
        }

        self.gigantamax_lookup = {
            group: {self.normalize_name(n) for n in names}
            for group, names in self.gigantamax_data.items()
        }

        self.name_to_types = defaultdict(list)
        for type_name, names in self.typing_data.items():
            for pokemon_name in names:
                self.name_to_types[pokemon_name.lower()].append(type_name)

        self.name_to_regions = defaultdict(list)
        for region_name, names in self.region_data.items():
            for pokemon_name in names:
                self.name_to_regions[pokemon_name.lower()].append(region_name)

        self._recognition_enabled = self._read_recognition_enabled()
        self._role_id_cache = {}
        self._type_channel_data = None
        self._type_channel_write_task = None
        self._spawn_log_count = 0

        # One InferenceSession is not safe/useful for concurrent run().
        # On a 32-vCPU host, keep a pool of single-thread sessions so
        # incense bursts actually run in parallel without starving the
        # event loop (HTTP, gateway, commands).
        self.session_pool = queue.SimpleQueue()
        self.student_session_pool = queue.SimpleQueue()
        self.session_pool.put(first_main_session)
        self.student_session_pool.put(first_student_session)
        for _ in range(INFERENCE_WORKERS - 1):
            self.session_pool.put(create_onnx_session(MODEL_PATH))
            self.student_session_pool.put(create_onnx_session(STUDENT_MODEL_PATH))

        self.inference_executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=INFERENCE_WORKERS,
            thread_name_prefix="onnx-inference"
        )
        self._spawn_send_semaphore = asyncio.Semaphore(SPAWN_SEND_CONCURRENCY)

        print(
            f"ONNX models loaded ({MODEL_PATH} + {STUDENT_MODEL_PATH}, "
            f"{INFERENCE_WORKERS} parallel sessions each, 1 CPU thread each)."
        )

        # family=AF_INET avoids a very common failure mode: aiohttp (no
        # Happy Eyeballs) may still be handed an IPv6 address for
        # cdn.discordapp.com / media.discordapp.net by the resolver even
        # on a nominally "IPv4-only" box, if any IPv6 interface/route is
        # present but not actually reachable. The SYN gets silently
        # dropped and the OS sits on it for its full connect-timeout
        # (commonly ~10-21s) before falling back to IPv4. That matches
        # the random 10s/20s spikes exactly. Pinning to IPv4 skips the
        # dead attempt entirely, regardless of the underlying cause.
        #
        # limit_per_host caps concurrent connections to a single host so
        # one saturated host can't starve the whole pool.
        connector = aiohttp.TCPConnector(
            limit=128,
            limit_per_host=64,
            ttl_dns_cache=300,
            keepalive_timeout=30,
            family=socket.AF_INET,
        )

        # No timeout was set before, so aiohttp's default (300s total)
        # applied - a bad connection could silently hang for 5 minutes.
        # These caps make worst-case latency bounded and predictable.
        # connect/sock_connect stay tight (2s) - a real TCP handshake to
        # Discord's CDN should never legitimately take longer than that,
        # and the earlier IPv4 pin already removed the dead-route case.
        #
        # sock_read is generous (5s) because the observed slow cases are
        # media.discordapp.net proxy cache-misses: Discord's proxy has
        # to fetch + transform the original image before it can start
        # streaming bytes, which can occasionally take a few seconds on
        # their end. That's not a stalled/dead connection, just a slow
        # one - killing it at 3s only to retry into the exact same slow
        # path doesn't help, it just doubles the wait before failing.
        timeout = aiohttp.ClientTimeout(
            total=7,
            connect=2,
            sock_connect=2,
            sock_read=5,
        )

        self.http_session = aiohttp.ClientSession(
            connector=connector,
            timeout=timeout
        )

    async def ensure_db_connected(self):
        if not db.pool:
            await db.connect()
        await warm_ping_caches(db, [guild.id for guild in self.bot.guilds])

    async def cog_unload(self):
        await self.http_session.close()
        self.inference_executor.shutdown(wait=False, cancel_futures=True)

    def _default_type_channel_data(self):
        return {
            channel_type: []
            for channel_type in (
                list(self.typing_data.keys())
                + list(self.region_data.keys())
            )
        }

    def _read_type_channel_data(self):
        data = self._default_type_channel_data()

        if TYPE_CHANNELS_PATH.exists():
            with TYPE_CHANNELS_PATH.open(
                "r",
                encoding="utf-8"
            ) as f:
                existing = json.load(f)

            for type_name, channel_ids in existing.items():
                cleaned_ids = []

                for channel_id in channel_ids:
                    try:
                        channel_int = int(channel_id)
                    except (TypeError, ValueError):
                        continue

                    if channel_int not in cleaned_ids:
                        cleaned_ids.append(channel_int)

                data[type_name] = cleaned_ids

        return data

    def _write_type_channel_data(self, data):
        with TYPE_CHANNELS_PATH.open(
            "w",
            encoding="utf-8"
        ) as f:
            json.dump(
                data,
                f,
                separators=(",", ":"),
            )

    def _ensure_type_channel_data(self):
        if self._type_channel_data is None:
            self._type_channel_data = self._read_type_channel_data()
        return self._type_channel_data

    def _schedule_type_channel_write(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._write_type_channel_data(self._ensure_type_channel_data())
            return
        if self._type_channel_write_task is None or self._type_channel_write_task.done():
            self._type_channel_write_task = loop.create_task(
                self._flush_type_channel_data()
            )

    async def _flush_type_channel_data(self):
        await asyncio.sleep(0.2)
        async with self.type_channels_lock:
            snapshot = copy.deepcopy(self._ensure_type_channel_data())
        await asyncio.to_thread(self._write_type_channel_data, snapshot)

    async def sync_type_channel_data(
        self,
        channel_id: int,
        types: list[str]
    ):
        async with self.type_channels_lock:
            data = self._ensure_type_channel_data()

            for type_name in list(data.keys()):
                data[type_name] = [
                    saved_id
                    for saved_id in data[type_name]
                    if saved_id != channel_id
                ]

            for type_name in types:
                data.setdefault(type_name, [])

                if channel_id not in data[type_name]:
                    data[type_name].append(channel_id)

            self._schedule_type_channel_write()

    async def get_saved_channels_for_type(
        self,
        type_name: str
    ):
        async with self.type_channels_lock:
            data = self._ensure_type_channel_data()

        return data.get(
            type_name.lower(),
            []
        )

    def get_pokemon_types(self, name: str):
        return list(self.name_to_types.get(name.lower(), []))

    def get_pokemon_regions(self, name: str):
        return list(self.name_to_regions.get(name.lower(), []))

    def normalize_name(self, name: str) -> str:
        return re.sub(
            r"[^a-z0-9]+",
            "",
            name.lower()
        )

    def get_rare_flags(self, name: str):
        norm_name = self.normalize_name(name)
        rares = []

        for group, names in self.rare_lookup.items():
            if norm_name in names:
                rares.append(group)

        return rares

    def get_regional_flags(self, name: str):
        norm_name = self.normalize_name(name)
        regionals = []

        for group, names in self.regional_lookup.items():
            if norm_name in names:
                regionals.append(group)

        return regionals

    def get_eeveelutions_paradox_flags(self, name: str):
        norm_name = self.normalize_name(name)
        ep = []

        for group, names in self.eeveelutions_paradox_lookup.items():
            if norm_name in names:
                ep.append(group)

        return ep

    def get_gigantamax_flags(self, name: str):
        norm_name = self.normalize_name(name)
        gmax = []

        for group, names in self.gigantamax_lookup.items():
            if norm_name in names:
                gmax.append(group)

        return gmax

    def _read_recognition_enabled(self) -> bool:
        try:
            with RECOG_PATH.open(
                "r",
                encoding="utf-8"
            ) as f:
                data = json.load(f)

            value = data.get(
                "recognition",
                data.get(
                    "recoginition",
                    True
                )
            )

            return bool(value)

        except FileNotFoundError:
            return True

        except Exception as e:
            print(
                f"⚠️ Failed to read {RECOG_PATH}: {e}"
            )

            return True

    def is_recognition_enabled(self) -> bool:
        return self._recognition_enabled

    async def _download_image_bytes(
        self,
        image_url: str
    ):
        """
        Download image bytes with one retry on timeout/connection error.

        Per-attempt sock_read is generous (5s, set on the session's
        ClientTimeout) to tolerate slow media.discordapp.net proxy
        cache-misses. But that means two attempts back-to-back could
        otherwise stack up to ~14s worst case - so the whole function
        (both attempts) is wrapped in an outer 8s budget. Whichever
        limit hits first wins; the retry only gets whatever time is
        left in that budget, and a slow-but-alive attempt 1 that eats
        most of the budget will get a correspondingly short (or zero)
        attempt 2 rather than a fresh full window.
        """
        async def _attempts():
            last_exc = None

            for attempt in range(2):
                try:
                    async with self.http_session.get(
                        image_url
                    ) as resp:

                        if resp.status != 200:
                            return None, f"❌ Download failed (HTTP {resp.status})."

                        return await resp.read(), None

                except (
                    asyncio.TimeoutError,
                    aiohttp.ClientConnectionError,
                    aiohttp.ServerDisconnectedError,
                ) as e:
                    last_exc = e

                    if attempt == 0:
                        continue

            return None, f"❌ Download failed after retry: {last_exc}"

        try:
            return await asyncio.wait_for(_attempts(), timeout=8)

        except asyncio.TimeoutError:
            return None, "❌ Download failed: exceeded 8s overall budget."

    async def predict_image_url(
        self,
        image_url: str
    ):
        try:
            img_bytes, dl_error = await self._download_image_bytes(
                image_url
            )

            if dl_error:
                return (
                    None,
                    None,
                    dl_error
                )

            loop = asyncio.get_event_loop()

            main_probs, student_probs, _preprocess_ms, _inference_ms = (
                await loop.run_in_executor(
                    self.inference_executor,
                    functools.partial(
                        run_dual_inference_from_pools,
                        self.session_pool,
                        self.student_session_pool,
                        img_bytes,
                    ),
                )
            )
            name, confidence = choose_prediction(
                main_probs,
                student_probs,
                self.idx_to_name,
                self.student_idx_to_name,
            )

            return (
                name,
                confidence,
                None
            )

        except Exception as e:
            return (
                None,
                None,
                f"❌ Prediction failed: {e}"
            )

    @commands.Cog.listener()
    async def on_message(
        self,
        message: discord.Message
    ):

        if (
            message.author.id != POKETWO_BOT_ID
            or not message.embeds
            or not (
                message.embeds[0].image
                and message.embeds[0].image.url
            )
        ):
            return

        # Only predict images from the two valid wild-spawn embed titles.
        embed_title = message.embeds[0].title or ""
        if not (
            embed_title == "A wild pokémon has appeared!"
            or re.fullmatch(
                r"Wild .+ fled\. A new wild pokémon has appeared!",
                embed_title
            )
        ):
            return

        if message.guild is None:
            return

        spawn_settings = await get_server_spawn_settings(
            message.guild.id,
            db,
        )
        naming_enabled = spawn_settings["naming"]
        shiny_hunt_prio = spawn_settings["shiny_hunt_prio"]
        copy_support = spawn_settings["copy_support"]
        if not naming_enabled:
            return

        if not self.is_recognition_enabled():
            return

        try:
            overall_start = time.perf_counter()
            image_url = message.embeds[0].image.url

            # Start the CDN download immediately so incense checks do not
            # add onto image latency.
            download_start = time.perf_counter()
            download_task = asyncio.create_task(
                self._download_image_bytes(image_url)
            )

            # Check incense tracking & max limits
            embed_footer = (
                message.embeds[0].footer.text
                if message.embeds[0].footer
                else None
            )

            is_active_incense, _is_20s, remaining = parse_incense_footer(
                embed_footer
            )

            # A normal spawn is the only spawn embed without a footer.
            # Any footer must describe an active incense spawn.
            if embed_footer and not is_active_incense:
                download_task.cancel()
                return

            incense_allowed = await update_and_check_incense(
                message.guild.id if message.guild else None,
                message.channel.id,
                embed_footer,
                db
            )

            # If this is an active incense spawn, enforce incense limit checks.
            # Normal spawns (no active incense footer) are predicted unconditionally.
            if is_active_incense and remaining is not None:
                if not incense_allowed:
                    download_task.cancel()
                    return

            # 1. Download image
            img_bytes, dl_error = await download_task

            download_ms = (
                time.perf_counter()
                - download_start
            ) * 1000

            if dl_error:
                print(
                    f"[spawn] download failed after "
                    f"{download_ms:.1f}ms: {dl_error}"
                )
                return

            # 2 & 3. Decode + preprocess + inference, all offloaded
            # together so none of it blocks the event loop.
            loop = asyncio.get_event_loop()

            main_probs, student_probs, preprocess_ms, inference_ms = (
                await loop.run_in_executor(
                    self.inference_executor,
                    functools.partial(
                        run_dual_inference_from_pools,
                        self.session_pool,
                        self.student_session_pool,
                        img_bytes,
                    ),
                )
            )
            name, confidence = choose_prediction(
                main_probs,
                student_probs,
                self.idx_to_name,
                self.student_idx_to_name,
            )
            if not name:
                return
            display_name = name[:1].upper() + name[1:]

            if confidence < CONF_THRESHOLD:
                return

            total_ms = (
                time.perf_counter()
                - overall_start
            ) * 1000

            spawn_log = (
                f"[spawn] download={download_ms:.1f}ms "
                f"preprocess={preprocess_ms:.1f}ms "
                f"inference={inference_ms:.1f}ms "
                f"total={total_ms:.1f}ms "
                f"name={name} conf={confidence:.3%}"
            )

            lookup_start = time.perf_counter()

            (
                hunters,
                collectors,
                reserves,
                type_ping_users,
                region_ping_users,
            ) = await asyncio.gather(
                get_users_hunting(name, message.guild.id, db),
                get_users_collecting(name, message.guild.id, db),
                get_users_reserved(name, message.guild.id, db),
                get_users_type_ping(name, message.guild.id, db),
                get_users_region_ping(name, message.guild.id, db),
            )

            rares = self.get_rare_flags(name)
            regionals = self.get_regional_flags(name)

            eeveelutions_paradox = (
                self.get_eeveelutions_paradox_flags(
                    name
                )
            )

            gigantamax = (
                self.get_gigantamax_flags(
                    name
                )
            )

            if not spawn_settings["ping_shiny"]:
                hunters = []
            if not spawn_settings["ping_collection"]:
                collectors = []
            if not spawn_settings["ping_reserves"]:
                reserves = []
            if not spawn_settings["ping_type"]:
                type_ping_users = []
            if not spawn_settings["ping_region"]:
                region_ping_users = []

            if is_only_ping_enabled() and not (
                hunters
                or collectors
                or reserves
                or type_ping_users
                or region_ping_users
            ):
                return

            rare_role_mentions = []
            if rares:
                mention = self._guild_role_mention(message.guild, "Rares")
                if mention:
                    rare_role_mentions.append(mention)

            regional_role_mentions = []
            if regionals:
                mention = self._guild_role_mention(message.guild, "Regionals")
                if mention:
                    regional_role_mentions.append(mention)

            eeveelutions_paradox_role_mentions = []
            if eeveelutions_paradox:
                mention = self._guild_role_mention(
                    message.guild, "Eeveelutions & Paradox"
                )
                if mention:
                    eeveelutions_paradox_role_mentions.append(mention)

            gigantamax_role_mentions = []
            if gigantamax:
                mention = self._guild_role_mention(message.guild, "Gigantamax")
                if mention:
                    gigantamax_role_mentions.append(mention)

            # ==================================================
            # PREDICTION MESSAGE
            # ==================================================

            reply_lines = []
            if naming_enabled:
                reply_lines.append(f"{display_name}: {confidence:.2%}")

            quest_ping_users = list(
                dict.fromkeys(type_ping_users + region_ping_users)
            )

            # ==================================================
            # RESERVE OVERRIDE
            #
            # If there is ANY reservation:
            # ONLY reserve pings are sent.
            #
            # No:
            # - shiny hunt pings
            # - collection pings
            # - rare role pings
            # - regional role pings
            # - Eeveelutions/Paradox role pings
            # - Gigantamax role pings
            # ==================================================

            if reserves:

                reply_lines.append(
                    "Reserve Pings: "
                    + ", ".join(
                        f"<@{uid}>"
                        for uid in reserves
                    )
                )

            else:

                # Normal ping behavior
                # when there is NO reservation.

                if hunters:
                    reply_lines.append(
                        "Shiny Hunt Pings: "
                        + ", ".join(
                            f"<@{uid}>"
                            for uid in hunters
                        )
                    )

                if collectors and (not shiny_hunt_prio or not hunters):
                    reply_lines.append(
                        "Collection Pings: "
                        + ", ".join(
                            f"<@{uid}>"
                            for uid in collectors
                        )
                    )

                if quest_ping_users:
                    reply_lines.append(
                        "Type/Region Quest Pings: "
                        + ", ".join(
                            f"<@{uid}>"
                            for uid in quest_ping_users
                        )
                    )

                if rare_role_mentions:
                    reply_lines.append(
                        "Rare Pings: "
                        + ", ".join(
                            rare_role_mentions
                        )
                    )

                if regional_role_mentions:
                    reply_lines.append(
                        "Regional Pings: "
                        + ", ".join(
                            regional_role_mentions
                        )
                    )

                if eeveelutions_paradox_role_mentions:
                    reply_lines.append(
                        "Eeveelutions & Paradox Pings: "
                        + ", ".join(
                            eeveelutions_paradox_role_mentions
                        )
                    )

                if gigantamax_role_mentions:
                    reply_lines.append(
                        "Gigantamax Pings: "
                        + ", ".join(
                            gigantamax_role_mentions
                        )
                    )

            if naming_enabled and copy_support:
                copy_name = (
                    "nidoran"
                    if name.casefold() in {"nidoranm", "nidoranf"}
                    else name
                )
                reply_lines.append(
                    f"Copy-Command: `@Pokétwo#8236 c {copy_name}`"
                )

            if reply_lines:
                send_start = time.perf_counter()
                await self._send_spawn_reply(
                    message.channel,
                    "\n".join(reply_lines),
                )
                send_ms = (time.perf_counter() - send_start) * 1000
            else:
                send_ms = 0.0

            lookup_ms = (time.perf_counter() - lookup_start) * 1000
            self._spawn_log_count += 1
            if self._spawn_log_count <= 5 or self._spawn_log_count % 25 == 0:
                print(
                    f"{spawn_log} lookup+send={lookup_ms:.1f}ms "
                    f"discord-send={send_ms:.1f}ms "
                    f"named={self._spawn_log_count}"
                )

            self._record_spawn_timing(
                inference_ms,
                (time.perf_counter() - overall_start) * 1000
            )

        except Exception as e:
            print(
                "⚠️ Prediction error:",
                e
            )

    async def _send_spawn_reply(self, channel, content: str):
        async with self._spawn_send_semaphore:
            await channel.send(content)

    def _guild_role_mention(self, guild, role_name: str):
        if guild is None:
            return None
        cache_key = (guild.id, role_name)
        role_id = self._role_id_cache.get(cache_key)
        role = guild.get_role(role_id) if role_id else None
        if role is None:
            role = discord.utils.get(guild.roles, name=role_name)
            if role is None:
                return None
            self._role_id_cache[cache_key] = role.id
        return role.mention

    @staticmethod
    def _log_background_task_exception(task: asyncio.Task):
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            print("⚠️ Background spawn task failed:", error)

    def _record_spawn_timing(self, inference_ms: float, response_ms: float):
        for key, value in (
            ("inference", inference_ms),
            ("response", response_ms),
        ):
            stats = self.timing_stats[key]
            if stats["min"] is None or value < stats["min"]:
                stats["min"] = value
            if stats["max"] is None or value > stats["max"]:
                stats["max"] = value
            stats["sum"] += value
            stats["count"] += 1

    def _format_ms(self, value) -> str:
        if value is None:
            return "`N/A`"
        return f"`{value:.2f}ms`"

    def _format_stat(self, key: str, kind: str) -> str:
        stats = self.timing_stats[key]
        if not stats["count"]:
            return "`N/A`"
        if kind == "min":
            return self._format_ms(stats["min"])
        if kind == "max":
            return self._format_ms(stats["max"])
        return self._format_ms(stats["sum"] / stats["count"])

    @commands.command(name="ping")
    @commands.guild_only()
    async def ping_type_channels(
        self,
        ctx: commands.Context,
        *,
        type_name: str = ""
    ):
        type_name = (type_name or "").strip().lower()

        if not type_name:
            latency_ms = self.bot.latency * 1000
            await ctx.send(f"🏓 Pong! `{latency_ms:.0f}ms`")
            return

        if (
            type_name not in self.typing_data
            and type_name not in self.region_data
        ):
            await ctx.send(
                f"❌ Unknown type: {type_name}"
            )
            return

        channel_ids = await self.get_saved_channels_for_type(
            type_name
        )

        if not channel_ids:
            await ctx.send(
                f"❌ No saved channels for {type_name}."
            )
            return

        sent_count = 0

        for channel_id in channel_ids:

            channel = (
                ctx.guild.get_channel(channel_id)
                or self.bot.get_channel(channel_id)
            )

            if channel is None:
                continue

            try:
                await channel.send(
                    ctx.author.mention
                )

                sent_count += 1

            except (
                discord.Forbidden,
                discord.HTTPException
            ):
                continue

        await ctx.send(
            f"✅ Pinged {ctx.author.mention} "
            f"in {sent_count} channel(s) for {type_name}."
        )

    @commands.command(name="predict")
    @commands.guild_only()
    async def predict_reply_embed(
        self,
        ctx: commands.Context
    ):

        reference = ctx.message.reference

        if (
            not reference
            or not reference.message_id
        ):
            await ctx.send(
                "❌ Reply to a message that has an embed image, "
                "then use `m!predict`."
            )
            return

        try:

            target_message = reference.resolved

            if (
                target_message is None
                or not isinstance(
                    target_message,
                    discord.Message
                )
            ):
                target_message = (
                    await ctx.channel.fetch_message(
                        reference.message_id
                    )
                )

        except (
            discord.NotFound,
            discord.Forbidden,
            discord.HTTPException
        ):
            await ctx.send(
                "❌ Could not access the replied message."
            )
            return

        if not target_message.embeds:
            await ctx.send(
                "❌ The replied message has no embeds."
            )
            return

        embed_with_image = next(
            (
                embed
                for embed in target_message.embeds
                if embed.image
                and embed.image.url
            ),
            None,
        )

        if embed_with_image is None:
            await ctx.send(
                "❌ The replied embed does not contain an image."
            )
            return

        name, confidence, error = (
            await self.predict_image_url(
                embed_with_image.image.url
            )
        )

        if error:
            await ctx.send(error)
            return

        if confidence < CONF_THRESHOLD:
            await ctx.send(
                f"❌ Not confident enough to guess this Pokémon "
                f"({confidence:.3%})."
            )
            return

        await ctx.send(
            f"Best Name: **{name}**\n"
            f"Confidence: {confidence:.3%}"
        )


async def setup(bot):
    await bot.add_cog(
        SpawnPredictor(bot)
    )