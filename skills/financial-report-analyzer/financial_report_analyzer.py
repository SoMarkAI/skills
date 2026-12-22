import argparse
import asyncio
import json
import time
from pathlib import Path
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
    ".doc",
    ".docx",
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
        description="SoMark 财报分析工具：将财报解析为 Markdown 或 JSON，供后续提取关键指标和分析风险"
    )
    parser.add_argument("-f", "--file", required=True, type=str, help="财报文件路径")
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default="./financial_report_output",
        help="输出目录（默认：./financial_report_output）",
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
        help='元素格式（JSON 对象），例如 \'{"image": "url", "formula": "latex", "table": "html", "cs": "image"}\'',
    )
    parser.add_argument(
        "--feature-config",
        type=parse_json_dict,
        default=DEFAULT_FEATURE_CONFIGS,
        help='功能配置（JSON 对象），例如 \'{"enable_text_cross_page": false, "enable_table_cross_page": false, "enable_inline_image": true}\'',
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default="",
        help="SoMark 官方 API 地址或已配置的私有化部署地址，"
        "例如 https://somark.cn/api/v1（中国大陆）或 https://somark.ai/api/v1（海外）",
    )
    return parser.parse_args()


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
    task_id = (body.get("data") or {}).get("task_id")
    if not task_id:
        raise RuntimeError("SoMark 未返回任务编号（task_id），无法查询解析进度。请检查服务地址和接口版本。")
    return task_id


async def poll_task(
    session: aiohttp.ClientSession,
    somark: somark_auth.Connection,
    task_id: str,
    max_retries: int = 300,
    interval: int = 2,
) -> dict:
    for _ in range(max_retries):
        await asyncio.sleep(interval)
        try:
            body = await somark.post(
                session, "/parse/async_check", lambda: aiohttp.FormData({"task_id": task_id})
            )
        except somark_auth.TemporaryError:
            continue

        data = body.get("data") or {}
        status = data.get("status")
        if status == "FAILED":
            raise RuntimeError(f"SoMark 解析失败（task_id={task_id}）。如需排查，请向技术支持提供任务编号。")
        if status == "SUCCESS":
            result = data.get("result") or {}
            return result.get("outputs") or result

    raise RuntimeError(f"等待解析结果超时（task_id={task_id}）。任务可能仍在执行，请先确认任务状态，避免重复提交。")


def validate_requested_outputs(outputs: dict[str, Any], output_formats: list[str]) -> None:
    if not isinstance(outputs, dict):
        raise RuntimeError("SoMark 返回的 outputs 字段格式有误，无法读取解析结果。")
    missing = [name for name in output_formats if outputs.get(name) is None]
    if missing:
        raise RuntimeError(f"SoMark 未返回请求的输出（{', '.join(missing)}）。请确认当前服务支持所选输出格式。")


async def main() -> None:
    args = parse_args()
    somark = somark_auth.connect_or_exit(args.base_url)

    file_path = Path(args.file).resolve()
    if not file_path.exists():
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

    print(f"\n开始解析财报：{file_path.name}")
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
        validate_requested_outputs(outputs, output_formats)

    elapsed = round(time.time() - start, 2)

    md_content = outputs.get("markdown", "")
    json_content = outputs.get("json", {})

    md_path = output_dir / f"{file_path.stem}.md"
    json_path = output_dir / f"{file_path.stem}.json"

    if md_content:
        md_path.write_text(md_content, encoding="utf-8")
        print(f"  Markdown 已保存：{md_path}")

    if json_content:
        json_path.write_text(
            json.dumps(json_content, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"  JSON 已保存：{json_path}")

 

    summary = {
        "file": str(file_path),
        "output_dir": str(output_dir),
        "base_url": somark.base_url,
        "markdown": str(md_path) if md_content else None,
        "json": str(json_path) if json_content else None,
        "elapsed_seconds": elapsed,
    }
    (output_dir / "parse_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"\n解析完成，耗时 {elapsed} 秒")
    print(f"输出目录：{output_dir}")


if __name__ == "__main__":
    with somark_auth.exit_on_error():
        asyncio.run(main())
