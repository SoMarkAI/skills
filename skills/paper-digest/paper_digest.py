import argparse
import asyncio
import json
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import aiohttp

import somark_auth

SUPPORTED_FORMATS = {
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".tiff",
    ".webp",
    ".heic",
    ".heif",
    ".gif",
    ".doc", ".docx",
}

SUPPORTED_OUTPUT_FORMATS = {"markdown", "json"}

SUPPORTED_ELEMENT_FORMATS = {
    "image": ["url", "base64", "none"],
    "formula": ["latex", "mathml", "ascii"],
    "table": ["html", "image", "markdown"],
    "cs": ["image"],
}

DEFAULT_ELEMENT_FORMATS = {
    "image": "url",
    "formula": "latex",
    "table": "html",
    "cs": "image",
}

DEFAULT_FEATURE_CONFIGS = {
    "enable_text_cross_page": False,
    "enable_table_cross_page": False,
    "enable_title_level_recognition": False,
    "enable_inline_image": True,
    "enable_table_image": True,
    "enable_image_understanding": True,
    "keep_header_footer": False,
    "enable_word_tracing": False,
    "enable_page_rotate": False,
}


def parse_json_list(value: str) -> list[str]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"JSON 数组格式有误，请检查第 {exc.lineno} 行第 {exc.colno} 列附近的内容。") from exc

    if not isinstance(parsed, list) or not parsed:
        raise argparse.ArgumentTypeError(
            '请使用 JSON 数组指定输出格式，例如 \'["markdown", "json"]\''
        )

    normalized: list[str] = []
    for item in parsed:
        if not isinstance(item, str) or not item.strip():
            raise argparse.ArgumentTypeError("请为每个输出格式提供非空字符串，例如 \"markdown\" 或 \"json\"。")
        normalized.append(item.strip())

    return normalized


def parse_json_dict(value: str) -> dict[str, Any]:
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"JSON 对象格式有误，请检查第 {exc.lineno} 行第 {exc.colno} 列附近的内容。") from exc

    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError(
            "请使用 JSON 对象，并用双引号括起字段名。"
        )

    for key, item in parsed.items():
        if isinstance(item, str) and not item.strip():
            raise argparse.ArgumentTypeError(f"字段 {key} 的值不能为空。请提供有效值或移除该字段。")
        if isinstance(item, str):
            parsed[key] = item.strip()

    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SoMark 学术论文精读工具：将论文解析为 Markdown 或 JSON，供后续生成研究卡片"
    )
    parser.add_argument("-f", "--file", required=True, type=str, help="论文文件路径")
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default="./paper_digest_output",
        help="输出目录（默认：./paper_digest_output）",
    )
    parser.add_argument(
        "--output-formats",
        type=parse_json_list,
        default=["markdown", "json"],
        help='输出格式（JSON 数组），例如 \'["markdown", "json"]\'',
    )
    parser.add_argument(
        "--element-formats",
        type=parse_json_dict,
        default=DEFAULT_ELEMENT_FORMATS,
        help='元素格式（JSON 对象），例如 \'{"image": "url", "formula": "latex", "table": "html"}\'',
    )
    parser.add_argument(
        "--feature-config",
        type=parse_json_dict,
        default=DEFAULT_FEATURE_CONFIGS,
        help='功能配置（JSON 对象），例如 \'{"enable_inline_image": true, "enable_table_image": true}\'',
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default="",
        help="SoMark 官方 API 地址或已配置的私有化部署地址，"
        "例如 https://somark.cn/api/v1（中国大陆）或 https://somark.ai/api/v1（海外）",
    )
    return parser.parse_args()


def task_data(body: dict) -> dict:
    # Do not echo remote messages, document text, or credentials to the terminal.
    code = body.get("code", 0)
    # Deployments can return a JSON string or use HTTP-style success codes.
    # Both the task ID and the result schema are checked independently.
    if type(code) not in (int, str) or code not in (0, "0", 200, "200"):
        detail = f"（错误码 {code}）" if type(code) is int and 0 < code < 1000000 else ""
        raise RuntimeError(f"SoMark 请求失败{detail}")
    if not isinstance(body.get("data"), dict):
        raise RuntimeError("SoMark 返回的任务数据格式有误，无法读取任务状态。")
    return body["data"]


async def submit_task(
    session: aiohttp.ClientSession,
    somark: somark_auth.Connection,
    file_path: Path,
    output_formats: list[str],
    element_formats: dict[str, str],
    feature_config: dict[str, bool],
) -> str:
    somark.check_upload(file_path)

    def build_form() -> aiohttp.FormData:
        data = aiohttp.FormData()
        data.add_field("file", file_path.read_bytes(), filename=file_path.name)
        for output_format in output_formats:
            data.add_field("output_formats", output_format)
        data.add_field("element_formats", json.dumps(element_formats, ensure_ascii=False))
        data.add_field("feature_config", json.dumps(feature_config, ensure_ascii=False))
        return data

    body = await somark.post(session, "/parse/async", build_form)
    task_id = task_data(body).get("task_id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", task_id):
        raise RuntimeError("SoMark 未返回有效的任务编号（task_id），无法查询解析进度。请检查服务地址和接口版本。")
    return task_id


async def poll_task(session: aiohttp.ClientSession, somark: somark_auth.Connection,
                    task_id: str, max_retries: int = 300, interval: int = 2) -> dict:
    for _ in range(max_retries):
        await asyncio.sleep(interval)
        try:
            body = await somark.post(
                session, "/parse/async_check", lambda: aiohttp.FormData({"task_id": task_id})
            )
        except somark_auth.TemporaryError:
            continue

        data = task_data(body)
        if data.get("task_id", task_id) != task_id:
            raise RuntimeError("SoMark 返回的任务编号与当前任务不一致，已停止处理以避免保存错误结果。")
        status = data.get("status")
        if status in ("QUEUING", "PROCESSING", "PARSING", "PENDING", "QUEUED", "RUNNING"):
            continue
        if status == "FAILED":
            raise RuntimeError(f"SoMark 解析失败（task_id={task_id}）。如需排查，请向技术支持提供任务编号。")
        result = data.get("result")
        if status != "SUCCESS" or not isinstance(result, dict):
            raise RuntimeError("SoMark 返回的任务状态或解析结果无效，无法保存文件。请向技术支持提供任务编号。")
        # Some private deployments return the requested fields directly in result.
        return result.get("outputs", result)

    raise RuntimeError(f"等待解析结果超时（task_id={task_id}）。任务可能仍在执行，请先确认任务状态，避免重复提交。")


def encode_output(name: str, value: Any) -> bytes:
    try:
        if name == "markdown":
            if not isinstance(value, str) or "\x00" in value or "\x1b" in value:
                raise RuntimeError("SoMark 返回的 Markdown 缺失或包含无效内容")
            return value.encode("utf-8")
        # Some private servers encode the JSON output once inside the response.
        if name == "json" and isinstance(value, str):
            value = json.loads(value)
        if name != "json" or not isinstance(value, (dict, list)):
            raise RuntimeError("SoMark 返回的 JSON 缺失或格式无效")
        # Compact encoding prevents indentation from amplifying deeply nested data.
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, RecursionError):
        raise RuntimeError("SoMark 返回的内容无法保存为有效的 UTF-8 文本") from None


def save_outputs(
    outputs: dict, output_formats: list[str], file_path: Path, output_dir: Path,
    base_url: str, elapsed: float,
) -> None:
    """Stage only requested, validated outputs. Replace files without following destination links."""
    if not isinstance(outputs, dict):
        raise RuntimeError("SoMark 返回的 outputs 字段格式有误，无法读取解析结果。")
    summary: dict[str, Any] = {
        "file": str(file_path), "output_dir": str(output_dir), "base_url": base_url,
        "markdown": None, "json": None, "elapsed_seconds": elapsed,
    }
    # A paper named parse_summary.pdf must not overwrite its own JSON with metadata.
    stem = file_path.stem if file_path.stem.casefold() != "parse_summary" else "parse_summary.paper"
    remaining = somark_auth.MAX_RESPONSE_BYTES
    with TemporaryDirectory(dir=output_dir) as temporary:
        staging = Path(temporary)
        for name, suffix in (("markdown", ".md"), ("json", ".json")):
            if name not in output_formats:
                continue
            payload = encode_output(name, outputs.get(name))
            remaining -= len(payload)
            if remaining < 0:
                raise RuntimeError("解析结果超过大小限制，请分段解析文档或减少 --output-formats 中的输出格式。")
            target = output_dir / (stem + suffix)
            (staging / target.name).write_bytes(payload)
            summary[name] = str(target)

        # Do not publish a partial result if validation of a later field fails.
        manifest = staging / "parse_summary.json"
        manifest.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        for staged in staging.iterdir():
            staged.chmod(0o600)
        for name in ("markdown", "json"):
            if summary[name]:
                target = Path(summary[name])
                (staging / target.name).replace(target)
                print(f"  {name} 已保存：{target}")
        manifest.replace(output_dir / manifest.name)


async def main() -> None:
    args = parse_args()
    somark = somark_auth.connect_or_exit(args.base_url)

    file_path = Path(args.file).resolve()
    if not file_path.is_file():
        print(f"错误：找不到文件，请检查文件路径（{file_path}）。")
        raise SystemExit(1)
    if file_path.suffix.lower() not in SUPPORTED_FORMATS:
        print(f"错误：不支持该文件格式（{file_path.suffix or '无扩展名'}）。支持的扩展名为 {', '.join(sorted(SUPPORTED_FORMATS))}。")
        raise SystemExit(1)

    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    output_formats = [output_format.strip() for output_format in args.output_formats]
    for output_format in output_formats:
        if output_format not in SUPPORTED_OUTPUT_FORMATS:
            supported = ", ".join(sorted(SUPPORTED_OUTPUT_FORMATS))
            print(f"错误：--output-formats 不支持 {output_format}。可选格式为 {supported}。")
            raise SystemExit(1)

    element_formats = DEFAULT_ELEMENT_FORMATS.copy()
    element_formats.update(args.element_formats)
    for key, value in element_formats.items():
        if key not in SUPPORTED_ELEMENT_FORMATS:
            supported = ", ".join(SUPPORTED_ELEMENT_FORMATS.keys())
            print(f"错误：--element-formats 不支持字段 {key}。可用字段为 {supported}。")
            raise SystemExit(1)
        if not isinstance(value, str):
            print(
                f"错误：--element-formats 中的 {key} 必须是字符串，请用双引号括起字段值。"
            )
            raise SystemExit(1)
        if value not in SUPPORTED_ELEMENT_FORMATS[key]:
            supported = ", ".join(SUPPORTED_ELEMENT_FORMATS[key])
            print(f"错误：--element-formats 中的 {key} 不支持 {value}。可选值为 {supported}。")
            raise SystemExit(1)

    feature_config = DEFAULT_FEATURE_CONFIGS.copy()
    feature_config.update(args.feature_config)
    for key, value in feature_config.items():
        if key not in DEFAULT_FEATURE_CONFIGS:
            supported = ", ".join(DEFAULT_FEATURE_CONFIGS.keys())
            print(f"错误：--feature-config 不支持字段 {key}。可用字段为 {supported}。")
            raise SystemExit(1)
        if not isinstance(value, bool):
            print(
                f"错误：--feature-config 中的 {key} 仅支持 true 或 false，请勿添加引号。"
            )
            raise SystemExit(1)

    # 字符级回溯：只在开启时发送；chars 只在 JSON 里，开启时一并请求 json
    if not feature_config.get("enable_word_tracing"):
        feature_config = {k: v for k, v in feature_config.items() if k != "enable_word_tracing"}
    elif "json" not in output_formats:
        output_formats = [*output_formats, "json"]
    # 页面方向矫正：默认关。后端可能默认开，所以关闭也要明说；私有部署可能不认识这个键，只在开启时发送
    page_rotate = feature_config.get("enable_page_rotate", False)
    feature_config = {k: v for k, v in feature_config.items() if k != "enable_page_rotate"}
    if page_rotate or somark.tier != "private":
        feature_config["enable_page_rotate"] = page_rotate

    print(f"\n开始解析论文：{file_path.name}")
    start = time.time()

    async with aiohttp.ClientSession() as session:
        print("  正在提交解析任务…")
        task_id = await submit_task(
            session,
            somark,
            file_path,
            output_formats,
            element_formats,
            feature_config,
        )
        print(f"  正在等待解析结果（task_id={task_id}）")
        outputs = await poll_task(session, somark, task_id)

    elapsed = round(time.time() - start, 2)
    save_outputs(outputs, output_formats, file_path, output_dir, somark.base_url, elapsed)

    print(f"\n解析完成，耗时 {elapsed} 秒")
    print(f"输出目录：{output_dir}")


if __name__ == "__main__":
    with somark_auth.exit_on_error():
        asyncio.run(main())
