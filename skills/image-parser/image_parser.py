import argparse
import json
import mimetypes
import time
import urllib.error
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import somark_auth

SUPPORTED_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".tiff",
    ".webp",
    ".heic",
    ".heif",
    ".gif",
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

SUPPORTED_FEATURE_CONFIGS = {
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
        description="使用 SoMark 识别图片中的文字，并提取文字边界框坐标。"
    )
    parser.add_argument("-f", "--file", type=str, help="单张图片的文件路径")
    parser.add_argument("-d", "--dir", type=str, help="批量解析的图片目录")
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default="./image_parser_output",
        help="输出目录（默认为 ./image_parser_output）",
    )
    parser.add_argument(
        "--api-key",
        type=str,
        default="",
        help="通过命令行传入 API Key 可能导致密钥出现在进程列表和命令历史中，建议使用 python somark_auth.py login 登录。",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="网络请求失败时的重试次数（默认 2 次）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=120,
        help="请求超时时间（秒，默认 120）",
    )
    parser.add_argument(
        "--include-without-bbox",
        action="store_true",
        help="保留缺少边界框坐标的文本",
    )



    parser.add_argument(
        "--output-formats",
        type=parse_json_list,
        default=["markdown", "json"],
        help='输出格式（JSON 数组，必须包含 json），例如 \'["markdown", "json"]\'',
    )

    parser.add_argument(
        "--element-formats",
        type=parse_json_dict,
        default={},
        help='元素格式（JSON 对象），例如 \'{"image": "url", "formula": "latex", "table": "html"}\'',
    )
    parser.add_argument(
        "--feature-config",
        type=parse_json_dict,
        default={},
        help='功能配置（JSON 对象），例如 \'{"enable_inline_image": true, "enable_table_image": true}\'',
    )
    parser.add_argument(
        "--save-json",
        action="store_true",
        help="将 SoMark 返回的 outputs.json 字段另存为 *.json",
    )
    parser.add_argument(
        "--save-response",
        action="store_true",
        help="将完整响应另存为 *.somark.response.json",
    )
    parser.add_argument(
        "--save-legacy-parsed",
        action="store_true",
        help="另存一份旧版文件 *.parsed.json，内容与 *.text_bbox.json 相同",
    )
    parser.add_argument(
        "--base-url",
        type=str,
        default="",
        help="SoMark 官方 API 地址或已配置的私有化部署地址，"
        "例如 https://somark.cn/api/v1（中国大陆）或 https://somark.ai/api/v1（海外）",
    )
    return parser.parse_args()


def resolve_input_and_images(args: argparse.Namespace) -> tuple[Path, list[Path]]:
    input_value = args.file or args.dir
    if not input_value:
        raise ValueError("请使用 -f 指定图片文件，或使用 -d 指定图片目录。")

    input_path = Path(input_value).resolve()
    if not input_path.exists():
        raise FileNotFoundError(f"找不到输入路径，请检查路径是否正确（{input_path}）。")

    if input_path.is_file():
        if input_path.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError(f"不支持该图片格式（{input_path.suffix or '无扩展名'}）。支持的扩展名为 {', '.join(sorted(SUPPORTED_IMAGE_EXTENSIONS))}。")
        return input_path, [input_path]

    images = [
        path
        for path in sorted(input_path.iterdir())
        if path.is_file() and path.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
    ]
    if not images:
        raise ValueError(f"目录 {input_path} 中未找到可解析的图片。支持的扩展名为 {', '.join(sorted(SUPPORTED_IMAGE_EXTENSIONS))}。")
    return input_path, images


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def build_multipart_data(
    file_path: Path,
    credential: dict[str, str],
    output_formats: list[str],
    element_formats: dict[str, str],
    feature_config: dict[str, bool],
) -> tuple[bytes, str]:
    boundary = f"somark-{uuid.uuid4().hex}"
    body = bytearray()

    def add_text_field(name: str, value: str) -> None:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        )
        body.extend(value.encode("utf-8"))
        body.extend(b"\r\n")



    for output_format in output_formats:
        add_text_field("output_formats", output_format)

    for name, value in credential.items():
        add_text_field(name, value)
    add_text_field("element_formats", json.dumps(element_formats, ensure_ascii=False))
    add_text_field("feature_config", json.dumps(feature_config, ensure_ascii=False))

    mime_type, _ = mimetypes.guess_type(file_path.name)
    mime_type = mime_type or "application/octet-stream"
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(
        (
            f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8")
    )
    body.extend(file_path.read_bytes())
    body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("utf-8"))

    return bytes(body), f"multipart/form-data; boundary={boundary}"


def decode_response(payload: bytes) -> dict[str, Any]:
    try:
        response = json.loads(payload.decode("utf-8"))
    except ValueError as error:
        raise RuntimeError("SoMark 返回的内容无法解析为 JSON，请核对服务地址。") from error
    if not isinstance(response, dict):
        raise RuntimeError("SoMark 返回的 JSON 结构有误，预期为对象。")
    return response


def http_error(error: urllib.error.HTTPError) -> RuntimeError:
    return RuntimeError(somark_auth.http_error_message(error.code))


def call_somark_sync(
    file_path: Path,
    timeout: int,
    somark: somark_auth.Connection,
    output_formats: list[str],
    element_formats: dict[str, str],
    feature_config: dict[str, bool],
    retries: int = 0,
) -> dict[str, Any]:
    somark.check_upload(file_path)
    # 同一张图片的所有重试共用一个幂等键，重试不会重复建任务。
    idempotency_key = str(uuid.uuid4())

    def build_body(credential: dict[str, str]) -> tuple[bytes, str]:
        return build_multipart_data(
            file_path=file_path,
            credential=credential,
            output_formats=output_formats,
            element_formats=element_formats,
            feature_config=feature_config,
        )

    for attempt in range(retries + 1):
        try:
            payload = somark.request("/parse/sync", build_body, timeout, idempotency_key)
        except urllib.error.HTTPError as error:
            raise http_error(error) from error
        except urllib.error.URLError as error:
            if attempt < retries:
                continue
            raise RuntimeError(f"无法连接 SoMark 服务（{error.reason}）。请检查网络和服务地址。") from error
        return wait_for_result(somark, decode_response(payload), timeout)

    raise RuntimeError("未能发送请求。请将 --retries 设为非负整数。")


def unfinished_task_id(response: dict[str, Any]) -> str | None:
    """重试可能命中首次请求已建的任务，此时接口立即返回任务快照而不等结果。返回要继续等待的任务。"""
    data = response.get("data")
    if not isinstance(data, dict) or data.get("result") is not None:
        return None
    task_id = data.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return None
    status = str(data.get("status") or "").strip().lower()
    if status == "failed":
        raise RuntimeError(f"SoMark 解析失败（task_id={task_id}）。如需排查，请向技术支持提供任务编号。")
    return task_id if status in {"waiting", "queuing", "processing", "converting", "success"} else None


def wait_for_result(
    somark: somark_auth.Connection, response: dict[str, Any], timeout: int, interval: float = 2.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        task_id = unfinished_task_id(response)
        if task_id is None:
            return response
        if time.monotonic() >= deadline:
            raise RuntimeError(f"等待解析结果超时（task_id={task_id}）。任务可能仍在执行，请先确认任务状态，避免重复提交。")
        time.sleep(interval)

        def build_body(credential: dict[str, str]) -> tuple[bytes, str]:
            form = urllib.parse.urlencode({**credential, "task_id": task_id})
            return form.encode("utf-8"), "application/x-www-form-urlencoded"

        try:
            response = decode_response(somark.request("/parse/async_check", build_body, timeout))
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise http_error(error) from error
        except (urllib.error.URLError, somark_auth.TemporaryError):
            pass  # 暂时性错误，下一轮再查。


def normalize_bbox(raw_bbox: Any) -> list[float] | None:
    # Coordinates are pixel values in [x1, y1, x2, y2] format (top-left to bottom-right)
    # as returned by SoMark API. Unit: pixels on the original image.
    if not isinstance(raw_bbox, list) or len(raw_bbox) != 4:
        return None
    if not all(is_number(value) for value in raw_bbox):
        return None

    x1, y1, x2, y2 = [float(value) for value in raw_bbox]
    if x2 < x1 or y2 < y1:
        return None
    return [x1, y1, x2, y2]


def extract_text_bbox_items(
    raw_json: dict[str, Any], include_without_bbox: bool
) -> tuple[list[dict[str, Any]], int]:
    pages = raw_json.get("pages")
    if not isinstance(pages, list):
        raise RuntimeError("SoMark 返回的 pages 字段格式有误，无法读取文字坐标。")

    items: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        page_num = page.get("page_num")
        blocks = page.get("blocks")
        if not isinstance(blocks, list):
            continue

        for block in blocks:
            if not isinstance(block, dict):
                continue
            content = block.get("content")
            if not isinstance(content, str):
                continue

            text = content.strip()
            if not text:
                continue

            bbox = normalize_bbox(block.get("bbox"))
            if bbox is None and not include_without_bbox:
                continue

            items.append(
                {
                    "text": text,
                    "bbox": bbox,
                    "page": page_num if isinstance(page_num, int) else None,
                    "role": (
                        block.get("type")
                        if isinstance(block.get("type"), str)
                        else "unknown"
                    ),
                }
            )

    return dedupe_items(items), len(pages)


def build_outputs(
    response: dict[str, Any],
    image_path: Path,
    include_without_bbox: bool,
    output_formats: list[str],
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    code = response.get("code")
    if code not in (0, 200):
        detail = f"（错误码 {code}）" if type(code) is int and 0 < code < 1000000 else ""
        raise RuntimeError(f"SoMark 请求失败{detail}，请检查服务地址和解析参数。")

    data = response.get("data") or {}
    result = data.get("result") or {}
    outputs = result.get("outputs") or {}

    raw_json = outputs.get("json")
    markdown = outputs.get("markdown")

    if not isinstance(raw_json, dict):
        raise RuntimeError("SoMark 未返回有效的 outputs.json，无法提取文字坐标。")
    if "markdown" in output_formats and not isinstance(markdown, str):
        raise RuntimeError("SoMark 未返回请求的 Markdown 内容，请确认当前服务支持此输出格式。")

    items, page_count = extract_text_bbox_items(
        raw_json=raw_json, include_without_bbox=include_without_bbox
    )

    text_bbox = {
        "image": str(image_path),
        "file_name": result.get("file_name") or image_path.name,
        "task_id": data.get("task_id"),
        "items": items,
        "stats": {
            "page_count": page_count,
            "item_count": len(items),
            "with_bbox": sum(1 for item in items if item.get("bbox") is not None),
        },
    }
    return (
        raw_json,
        text_bbox,
        markdown if isinstance(markdown, str) else None,
    )


def dedupe_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    deduped: list[dict[str, Any]] = []
    for item in items:
        bbox = item.get("bbox")
        bbox_key = tuple(bbox) if isinstance(bbox, list) else None
        key = (item.get("text"), bbox_key, item.get("page"), item.get("role"))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def main() -> None:
    args = parse_args()
    input_path, images = resolve_input_and_images(args)
    somark = somark_auth.connect_or_exit(args.base_url, args.api_key)

    output_formats = [output_format.strip() for output_format in args.output_formats]
    if not output_formats:
        raise ValueError("请在 --output-formats 中至少指定一种输出格式。")
    for output_format in output_formats:
        if output_format not in SUPPORTED_OUTPUT_FORMATS:
            supported = ", ".join(sorted(SUPPORTED_OUTPUT_FORMATS))
            raise ValueError(f"--output-formats 不支持 {output_format}。可选格式为 {supported}。")
    if "json" not in output_formats:
        raise ValueError("提取文字坐标需要 JSON 数据，请在 --output-formats 中包含 json。")



    element_formats = DEFAULT_ELEMENT_FORMATS.copy()
    element_formats.update(args.element_formats)
    for key, value in element_formats.items():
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

    feature_config = SUPPORTED_FEATURE_CONFIGS.copy()
    feature_config.update(args.feature_config)
    for key, value in feature_config.items():
        if key not in SUPPORTED_FEATURE_CONFIGS:
            supported = ", ".join(SUPPORTED_FEATURE_CONFIGS.keys())
            raise ValueError(f"--feature-config 不支持字段 {key}。可用字段为 {supported}。")
        if not isinstance(value, bool):
            raise ValueError(
                f"--feature-config 中的 {key} 仅支持 true 或 false，请勿添加引号。"
            )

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

    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    summary: list[dict[str, Any]] = []
    for image_path in images:
        response = call_somark_sync(
            file_path=image_path,
            timeout=args.timeout,
            somark=somark,
            output_formats=output_formats,
            element_formats=element_formats,
            feature_config=feature_config,
            retries=args.retries,
        )

        raw_json, text_bbox, markdown = build_outputs(
            response=response,
            image_path=image_path,
            include_without_bbox=args.include_without_bbox,
            output_formats=output_formats,
        )

        text_bbox_path = output_dir / f"{image_path.stem}.text_bbox.json"
        text_bbox_path.write_text(
            json.dumps(text_bbox, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        markdown_path: Path | None = None
        if markdown:
            markdown_path = output_dir / f"{image_path.stem}.md"
            markdown_path.write_text(markdown, encoding="utf-8")

        

        json_path: Path | None = None
        # 开启字符级回溯时 chars 只在原始 JSON 里，必须落盘
        if args.save_json or feature_config.get("enable_word_tracing"):
            json_path = output_dir / f"{image_path.stem}.json"
            json_path.write_text(
                json.dumps(raw_json, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        response_path: Path | None = None
        if args.save_response:
            response_path = output_dir / f"{image_path.stem}.somark.response.json"
            response_path.write_text(
                json.dumps(response, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        parsed_path: Path | None = None
        if args.save_legacy_parsed:
            parsed_path = output_dir / f"{image_path.stem}.parsed.json"
            parsed_path.write_text(
                json.dumps(text_bbox, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        entry: dict[str, Any] = {
            "image": str(image_path),
            "text_bbox": str(text_bbox_path),
            "markdown": str(markdown_path) if markdown_path else None,
            "item_count": text_bbox["stats"]["item_count"],
            "page_count": text_bbox["stats"]["page_count"],
        }
      
        if json_path:
            entry["json"] = str(json_path)
        if response_path:
            entry["response"] = str(response_path)
        if parsed_path:
            entry["parsed"] = str(parsed_path)
        summary.append(entry)

    index = {
        "input": str(input_path),
        "output_dir": str(output_dir),
        "base_url": somark.base_url,
        "results": summary,
    }
    index_path = output_dir / "results_index.json"
    index_path.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"完成：共处理 {len(summary)} 个文件（同步解析）")
    print(f"结果索引：{index_path}")


if __name__ == "__main__":
    with somark_auth.exit_on_error():
        main()
