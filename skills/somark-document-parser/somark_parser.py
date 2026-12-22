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
    ".jp2",
    ".dib",
    ".ppm",
    ".pgm",
    ".pbm",
    ".gif",
    ".heic",
    ".heif",
    ".webp",
    ".xpm",
    ".tga",
    ".dds",
    ".xbm",
    ".doc",
    ".docx",
    ".ppt",
    ".pptx",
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

    if not isinstance(parsed, list):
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
    parser = argparse.ArgumentParser(description="SoMark 文档解析工具")
    input_group = parser.add_mutually_exclusive_group(required=True)
    input_group.add_argument("-f", "--file", type=str, help="要解析的文件路径")
    input_group.add_argument("-d", "--dir", type=str, help="要解析的文件夹路径")
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default=".",
        help="输出目录（可选，默认：当前目录）",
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


def resolve_input_paths(args: argparse.Namespace) -> tuple[Path, list[Path]]:
    input_path = Path(args.file or args.dir).resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"找不到输入路径，请检查路径是否正确（{input_path}）。")

    if input_path.is_file():
        if input_path.suffix.lower() not in SUPPORTED_FORMATS:
            raise ValueError(f"不支持该文件格式（{input_path.suffix or '无扩展名'}）。支持的扩展名为 {', '.join(sorted(SUPPORTED_FORMATS))}。")
        return input_path, [input_path]

    files_list = sorted(
        [
            path
            for path in input_path.iterdir()
            if path.is_file() and path.suffix.lower() in SUPPORTED_FORMATS
        ],
        key=lambda path: path.name,
    )
    if not files_list:
        raise ValueError(f"目录 {input_path} 中未找到可解析的文件。支持的扩展名为 {', '.join(sorted(SUPPORTED_FORMATS))}。")
    return input_path, files_list


def normalize_output_formats(output_formats: list[str]) -> list[str]:
    normalized = [output_format.strip() for output_format in output_formats]
    if not normalized:
        raise ValueError("请在 --output-formats 中至少指定一种输出格式。")
    for output_format in normalized:
        if output_format not in SUPPORTED_OUTPUT_FORMATS:
            supported = ", ".join(sorted(SUPPORTED_OUTPUT_FORMATS))
            raise ValueError(f"--output-formats 不支持 {output_format}。可选格式为 {supported}。")
    return normalized


def normalize_element_formats(element_formats: dict[str, Any]) -> dict[str, str]:
    normalized = DEFAULT_ELEMENT_FORMATS.copy()
    normalized.update(element_formats)

    for key, value in normalized.items():
        if key not in SUPPORTED_ELEMENT_FORMATS:
            supported = ", ".join(SUPPORTED_ELEMENT_FORMATS.keys())
            raise ValueError(f"--element-formats 不支持字段 {key}。可用字段为 {supported}。")
        if not isinstance(value, str):
            raise ValueError(
                f"--element-formats 中的 {key} 必须是字符串，请用双引号括起字段值。"
            )
        if value not in SUPPORTED_ELEMENT_FORMATS[key]:
            supported = ", ".join(SUPPORTED_ELEMENT_FORMATS[key])
            raise ValueError(f"--element-formats 中的 {key} 不支持 {value}。可选值为 {supported}。")

    return normalized


def normalize_feature_config(feature_config: dict[str, Any]) -> dict[str, bool]:
    normalized = DEFAULT_FEATURE_CONFIGS.copy()
    normalized.update(feature_config)

    for key, value in normalized.items():
        if key not in DEFAULT_FEATURE_CONFIGS:
            supported = ", ".join(DEFAULT_FEATURE_CONFIGS.keys())
            raise ValueError(f"--feature-config 不支持字段 {key}。可用字段为 {supported}。")
        if not isinstance(value, bool):
            raise ValueError(
                f"--feature-config 中的 {key} 仅支持 true 或 false，请勿添加引号。"
            )

    return normalized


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
        data = aiohttp.FormData(quote_fields=False)
        filename = file_path.name
        if "\r" in filename or "\n" in filename:
            raise ValueError("文件名中含有换行符，请重命名后重试。")
        data.add_field("file", file_path.read_bytes(), filename=filename)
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
    max_retries: int = 1000,
    interval: int = 2,
) -> dict[str, Any]:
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
            # 保留完整 API 响应：code、message 和 data（含任务元数据与 result）。
            return body

    raise RuntimeError(f"等待解析结果超时（task_id={task_id}）。任务可能仍在执行，请先确认任务状态，避免重复提交。")


def get_task_data(api_response: dict[str, Any]) -> dict[str, Any]:
    data = api_response.get("data")
    return data if isinstance(data, dict) else {}


def get_outputs(api_response: dict[str, Any]) -> dict[str, Any]:
    result = get_task_data(api_response).get("result")
    if not isinstance(result, dict):
        return {}
    outputs = result.get("outputs")
    return outputs if isinstance(outputs, dict) else {}


def extract_metadata(api_response: dict[str, Any]) -> tuple[int, int]:
    metadata = get_task_data(api_response).get("metadata")
    if not isinstance(metadata, dict):
        return 0, 0

    page_count = metadata.get("page_num", 0)
    token_count = metadata.get("token_count", 0)
    return (
        page_count if isinstance(page_count, int) else 0,
        token_count if isinstance(token_count, int) else 0,
    )


def validate_requested_outputs(outputs: dict[str, Any], output_formats: list[str]) -> None:
    if not isinstance(outputs, dict):
        raise RuntimeError("SoMark 返回的 outputs 字段格式有误，无法读取解析结果。")
    missing = [name for name in output_formats if outputs.get(name) is None]
    if missing:
        raise RuntimeError(f"SoMark 未返回请求的输出（{', '.join(missing)}）。请确认当前服务支持所选输出格式。")


def save_outputs(
    output_dir: Path, file_path: Path, api_response: dict[str, Any]
) -> dict[str, Any]:
    outputs = get_outputs(api_response)
    md_content = outputs.get("markdown", "")
    has_json_output = outputs.get("json") is not None


    md_path = output_dir / f"{file_path.stem}.md"
    json_path = output_dir / f"{file_path.stem}.json"
 


    if md_content:
        md_path.write_text(md_content, encoding="utf-8")
        print(f"  Markdown 已保存：{md_path}")

    if has_json_output:
        json_path.write_text(
            json.dumps(api_response, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"  完整 JSON 已保存：{json_path}")

   

    page_count, token_count = extract_metadata(api_response)
    return {
        "status": "success",
        "file": str(file_path),
        "markdown": str(md_path) if md_content else None,
        "json": str(json_path) if has_json_output else None,
       
        "page_count": page_count,
        "token_count": token_count,
    }


async def process_file_async(
    session: aiohttp.ClientSession,
    somark: somark_auth.Connection,
    file_path: Path,
    output_dir: Path,
    output_formats: list[str],
    element_formats: dict[str, str],
    feature_config: dict[str, bool],
) -> dict[str, Any]:
    print(f"\n开始解析：{file_path.name}")
    start_time = time.time()

    try:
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
        api_response = await poll_task(session, somark, task_id)
        outputs = get_outputs(api_response)
        validate_requested_outputs(outputs, output_formats)

        elapsed = round(time.time() - start_time, 2)
        entry = save_outputs(output_dir, file_path, api_response)
        entry["elapsed_seconds"] = elapsed

        print(f"  页数：{entry['page_count']}")
        print(f"  Token 数：{entry['token_count']}")
        print(f"  耗时：{elapsed} 秒")
        return entry
    except Exception as exc:
        elapsed = round(time.time() - start_time, 2)
        print(f"  文件处理失败：{exc}")
        return {
            "status": "failed",
            "file": str(file_path),
            "error": str(exc),
            "elapsed_seconds": elapsed,
        }


async def main() -> None:
    args = parse_args()
    somark = somark_auth.connect_or_exit(args.base_url)

    try:
        input_path, files_list = resolve_input_paths(args)
        output_formats = normalize_output_formats(args.output_formats)
        element_formats = normalize_element_formats(args.element_formats)
        feature_config = normalize_feature_config(args.feature_config)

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
    except (FileNotFoundError, ValueError) as exc:
        print(f"错误：{exc}")
        raise SystemExit(1) from exc

    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"找到 {len(files_list)} 个文件待处理")
    print(f"输出目录：{output_dir}")

    results: list[dict[str, Any]] = []
    async with aiohttp.ClientSession() as session:
        for file_path in files_list:
            entry = await process_file_async(
                session,
                somark,
                file_path,
                output_dir,
                output_formats,
                element_formats,
                feature_config,
            )
            results.append(entry)

    index = {
        "input": str(input_path),
        "output_dir": str(output_dir),
        "request_options": {
            "base_url": somark.base_url,
            "output_formats": output_formats,
            "element_formats": element_formats,
            "feature_config": feature_config,
        },
        "results": results,
    }
    index_path = output_dir / "results_index.json"
    index_path.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    success_count = sum(1 for entry in results if entry.get("status") == "success")
    failed_count = len(results) - success_count
    print(f"\n完成：成功 {success_count} 个，失败 {failed_count} 个")
    print(f"结果索引：{index_path}")

    if failed_count:
        raise SystemExit(1)


if __name__ == "__main__":
    with somark_auth.exit_on_error():
        asyncio.run(main())
