import json
import os
import re
import tempfile
import textwrap
from concurrent.futures import ProcessPoolExecutor
from enum import Enum
from functools import wraps
from glob import glob
from time import monotonic, time
from typing import Any, Dict, List, Optional, Type, Union

from lexoid.core.browse.agents import plan_task
from lexoid.core.browse.events import BrowseEventListener, VerificationHandler
from lexoid.core.browse.model_provider import create_chat_client
from lexoid.core.browse.orchestrator import run_task
from lexoid.core.browse.policy import DEFAULT_SEARCH_URL
from lexoid.core.browse.schemas import (
    BrowseErrorCode,
    BrowseLimits,
    BrowseModelConfig,
    BrowseResult,
    BrowseTask,
)
from lexoid.core.conversion_utils import (
    convert_doc_to_base64_images,
    convert_schema_to_dict,
    convert_to_pdf,
)
from lexoid.core.parse_type.llm_parser import (
    create_response,
    get_api_provider_for_model,
    parse_llm_doc,
)
from lexoid.core.parse_type.static_parser import parse_static_doc
from lexoid.core.prompt_templates import (
    LATEX_FIRST_PAGE_PROMPT,
    LATEX_LAST_PAGE_PROMPT,
    LATEX_MIDDLE_PAGE_PROMPT,
    LATEX_USER_PROMPT,
)
from lexoid.core.utils import (
    DEFAULT_MAX_IMAGE_DIMENSION,
    DEFAULT_STATIC_FRAMEWORK,
    bbox_router,
    create_sub_pdf,
    download_file,
    get_default_llm_config,
    get_file_type,
    get_webpage_soup,
    has_image_in_pdf,
    is_supported_file_type,
    is_supported_url_file_type,
    recursive_read_html,
    resize_image_if_needed,
    router,
    split_pdf,
)
from loguru import logger


class ParserType(Enum):
    LLM_PARSE = "LLM_PARSE"
    STATIC_PARSE = "STATIC_PARSE"
    AUTO = "AUTO"


def _set_default_llm_defaults(kwargs: dict[str, Any]) -> None:
    """Apply DEFAULT_LLM when no model was explicitly selected."""
    if kwargs.get("model") is not None:
        return

    defaults = get_default_llm_config()
    kwargs["model"] = defaults["model"]
    if kwargs.get("thinking_level") is None:
        kwargs["thinking_level"] = defaults["thinking_level"]


async def browse(
    query: str | BrowseTask,
    *,
    model_config: str | BrowseModelConfig | dict[str, Any] | None = None,
    cdp_url: str | None = None,
    user_data_dir: str | os.PathLike[str] | None = None,
    channel: str | None = None,
    headless: bool = True,
    mute_audio: bool = True,
    limits: BrowseLimits | None = None,
    event_listener: BrowseEventListener | None = None,
    on_verification_required: VerificationHandler | None = None,
    default_search_url: str = DEFAULT_SEARCH_URL,
) -> BrowseResult:
    """Run an evidence-grounded browser task automation.

    The ``model_config`` parameter controls which LLM model is used for each
    role:
    - planner interprets the task,
    - navigator drives browser actions,
    - extractor creates evidence claims,
    - assessor judges evidence and proposes follow-ups, and
    - synthesizer writes from validated claims.
    Pass a single model string to use that model for all roles, or a mapping/BrowseModelConfig
      to override individual roles. Lexoid retains browser lifecycle, policy,
      provenance, pagination, and tab ownership.
    Pass ``user_data_dir`` (or set ``LEXOID_GHOST_PROFILE_DIR``) to use a
      dedicated persistent browser profile, and ``channel`` (or
      ``LEXOID_GHOST_CHANNEL``) to select a specific browser distribution such
      as ``"chrome"`` (auto-preferred with Chromium fallback when unset).
    Locally launched Chromium browsers require an environment that supports
      Chromium sandboxing; CDP-attached browsers retain their own settings.
    Audio is muted by default for browsers Lexoid launches; set ``mute_audio``
    to ``False`` to keep audio enabled. This option does not change CDP sessions.
    When a hCaptcha or reCAPTCHA challenge blocks the task in a visible browser,
      ``on_verification_required`` is awaited with a ``VerificationRequest`` so a
      person can complete it in that tab; return ``True`` when done and Lexoid
      re-checks the page before continuing. Without it, or when headless, the
      task stops with ``coverage.stop_reason == "verification_required"``. Use a
      persistent ``user_data_dir`` or ``cdp_url`` to keep the site's session.
    For planner-based open-ended queries without a supplied source, set
    ``default_search_url`` to choose the starting search provider. It defaults
    to Google and must be a supported search provider URL. This setting does
    not change the conservative no-planner path or explicit source requests.
    For unrestricted tasks starting with a search provider, the permitted
    fallbacks are Bing, Brave, and DuckDuckGo; Google is not a fallback.
    """
    started_monotonic = monotonic()
    cfg = BrowseModelConfig.from_value(model_config)
    resolved_models = {
        role: cfg.for_role(role)
        for role in ("planner", "navigator", "assessor", "extractor", "synthesizer")
    }
    models_to_validate = {
        model
        for model in (
            cfg.default_model,
            resolved_models["planner"],
            resolved_models["navigator"],
            resolved_models["assessor"],
            resolved_models["extractor"],
            resolved_models["synthesizer"],
        )
        if model is not None
    }
    for model in models_to_validate:
        try:
            get_api_provider_for_model(model)
        except ValueError as error:
            raise ValueError(
                f"{BrowseErrorCode.MODEL_UNSUPPORTED.value}: {model}"
            ) from error
    effective_limits = limits or BrowseLimits()
    if isinstance(query, BrowseTask):
        task = query
    else:
        planner_model = resolved_models["planner"]
        client = create_chat_client(planner_model) if planner_model else None
        task, _ = await plan_task(
            query,
            client,
            effective_limits,
            role_options=cfg.options_for_role("planner"),
            default_search_url=default_search_url,
        )
    return await run_task(
        task,
        cdp_url=cdp_url,
        user_data_dir=user_data_dir,
        channel=channel,
        headless=headless,
        mute_audio=mute_audio,
        event_listener=event_listener,
        on_verification_required=on_verification_required,
        navigator_client=(
            create_chat_client(resolved_models["navigator"])
            if resolved_models["navigator"]
            else None
        ),
        navigator_options=cfg.options_for_role("navigator"),
        assessor_client=(
            create_chat_client(resolved_models["assessor"])
            if resolved_models["assessor"]
            else None
        ),
        assessor_options=cfg.options_for_role("assessor"),
        extractor_client=(
            create_chat_client(resolved_models["extractor"])
            if resolved_models["extractor"]
            else None
        ),
        extractor_options=cfg.options_for_role("extractor"),
        synthesizer_client=(
            create_chat_client(resolved_models["synthesizer"])
            if resolved_models["synthesizer"]
            else None
        ),
        synthesizer_options=cfg.options_for_role("synthesizer"),
        started_monotonic=started_monotonic,
    )


def retry_with_different_parser_type(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            if len(args) > 0:
                kwargs["path"] = args[0]
            parser_type = args[1] if len(args) > 1 else kwargs.get("parser_type")
            if parser_type is None:
                parser_type = ParserType.AUTO
            elif isinstance(parser_type, str):
                parser_type = ParserType[parser_type.upper()]

            if parser_type == ParserType.AUTO:
                router_priority = kwargs.get("router_priority", "speed")
                autoselect_llm = kwargs.get("autoselect_llm", False)
                if router_priority == "cost" and has_image_in_pdf(kwargs["path"]):
                    # Handling this outside of router to allow for multiple func calls
                    kwargs["parser_type"] = ParserType.STATIC_PARSE
                    kwargs["framework"] = "paddleocr"
                    result = func(**kwargs)
                    character_threshold = kwargs.get("character_threshold", 100)
                    len_result = len(result["raw"].strip())
                    if len_result < character_threshold:
                        logger.debug(
                            f"Low character count detected ({len_result} < {character_threshold}), returning result"
                        )
                        return result
                    logger.debug(
                        f"Character count above threshold ({len_result} >= {character_threshold}), switching to LLM_PARSE"
                    )
                    kwargs["parser_type"] = ParserType.LLM_PARSE
                    _set_default_llm_defaults(kwargs)
                    return func(**kwargs)
                routed_parser_type, model = router(
                    kwargs["path"], router_priority, autoselect_llm=autoselect_llm
                )
                if model is not None and kwargs.get("model") is None:
                    kwargs["model"] = model
                parser_type = ParserType[routed_parser_type]
                logger.debug(f"Auto-detected parser type: {parser_type}")
                kwargs["routed"] = True
            kwargs["parser_type"] = parser_type
            parser_type = kwargs.get("parser_type")
            if isinstance(parser_type, str):
                parser_type = ParserType[parser_type]
            if parser_type == ParserType.LLM_PARSE:
                _set_default_llm_defaults(kwargs)
            return func(**kwargs)
        except Exception as e:
            if kwargs.get("retry_on_fail", True) is False:
                logger.error(
                    f"Parsing failed with error: {e}. No fallback parser available."
                )
                raise e
            parse_type = kwargs.get("parser_type")
            routed = kwargs.get("routed", False)
            if parse_type == ParserType.LLM_PARSE and routed:
                logger.warning(
                    f"LLM_PARSE failed with error: {e}. Retrying with STATIC_PARSE."
                )
                kwargs["parser_type"] = ParserType.STATIC_PARSE
                kwargs["routed"] = False
                return func(**kwargs)
            elif parse_type == ParserType.STATIC_PARSE and routed:
                logger.warning(
                    f"STATIC_PARSE failed with error: {e}. Retrying with LLM_PARSE."
                )
                kwargs["parser_type"] = ParserType.LLM_PARSE
                kwargs["routed"] = False
                return func(**kwargs)
            else:
                logger.error(
                    f"Parsing failed with error: {e}. No fallback parser available."
                )
                raise e

    return wrapper


@retry_with_different_parser_type
def parse_chunk(path: str, parser_type: ParserType, **kwargs) -> Dict:
    """
    Parses a file using the specified parser type.

    Args:
        path (str): The file path or URL.
        parser_type (ParserType): The type of parser to use (LLM_PARSE, STATIC_PARSE, or AUTO).
        **kwargs: Additional arguments for the parser.

    Returns:
        Dict: Dictionary containing:
            - raw: Full markdown content as string
            - segments: List of dictionaries with metadata and content
            - title: Title of the document
            - url: URL if applicable
            - parent_title: Title of parent doc if recursively parsed
            - recursive_docs: List of dictionaries for recursively parsed documents
            - token_usage: Dictionary containing token usage statistics
            - parser_used: Which parser was actually used
    """
    kwargs["start"] = (
        int(os.path.basename(path).split("_")[1]) - 1 if kwargs.get("split") else 0
    )
    if parser_type == ParserType.STATIC_PARSE:
        logger.debug("Using static parser")
        result = parse_static_doc(path, **kwargs)
    else:
        logger.debug("Using LLM parser")
        result = parse_llm_doc(path, **kwargs)

    result["parser_used"] = parser_type

    # Log page numbers that were parsed in this chunk
    try:
        pages = [
            seg.get("metadata", {}).get("page")
            for seg in result.get("segments", [])
            if seg.get("metadata") and "page" in seg.get("metadata", {})
        ]
        if pages:
            logger.debug(
                f"Completed parsing pages: {pages} for file: {os.path.basename(path)}"
            )
    except Exception as e:
        # Non-fatal: logging should not break parsing
        logger.warning(f"Failed to log parsed page numbers: {e}")
    return_bboxes = kwargs.get("return_bboxes", False)
    segments = result.get("segments") or []
    has_bboxes = bool(segments[0].get("bboxes")) if segments else False
    bbox_framework = kwargs.get("bbox_framework", None)
    framework = kwargs.get("framework", DEFAULT_STATIC_FRAMEWORK)
    bbox_framework_different = bbox_framework and bbox_framework != framework
    if return_bboxes and (not has_bboxes or bbox_framework_different):
        logger.debug("Extracting bounding boxes...")
        if kwargs.get("bbox_framework", "auto") == "auto":
            kwargs["bbox_framework"] = bbox_router(path)
        kwargs["parser_type"] = ParserType.STATIC_PARSE
        kwargs["framework"] = kwargs["bbox_framework"]
        result_static = parse_static_doc(path, **kwargs)
        for i, segment in enumerate(result["segments"]):
            if i < len(result_static["segments"]):
                segment["bboxes"] = result_static["segments"][i].get("bboxes", [])

    return result


def parse_chunk_list(
    file_paths: List[str], parser_type: ParserType, kwargs: Dict
) -> Dict:
    """
    Parses a list of files using the specified parser type.

    Args:
        file_paths (list): List of file paths.
        parser_type (ParserType): The type of parser to use.
        kwargs (dict): Additional arguments for the parser.

    Returns:
        Dict: Dictionary containing parsed document data
    """
    combined_segments = []
    raw_texts = []
    parsers_used = []
    token_usage = {"input": 0, "output": 0, "llm_page_count": 0}
    for file_path in file_paths:
        result = parse_chunk(file_path, parser_type, **kwargs)
        combined_segments.extend(result["segments"])
        raw_texts.append(result["raw"])
        parser_used = result.get("parser_used")
        parsers_used.append(parser_used.value if parser_used else "UNKNOWN")
        if parser_used == ParserType.LLM_PARSE and "token_usage" in result:
            token_usage["input"] += result["token_usage"]["input"]
            token_usage["output"] += result["token_usage"]["output"]
            token_usage["llm_page_count"] += len(result["segments"])
    token_usage["total"] = token_usage["input"] + token_usage["output"]

    return {
        "raw": "\n\n".join(raw_texts),
        "segments": combined_segments,
        "title": kwargs.get("title", ""),
        "url": kwargs.get("url", ""),
        "parent_title": kwargs.get("parent_title", ""),
        "recursive_docs": [],
        "token_usage": token_usage,
        "parsers_used": parsers_used,
    }


def parse(
    path: str,
    parser_type: Union[str, ParserType] = "AUTO",
    pages_per_split: int = 4,
    max_processes: int = 4,
    **kwargs,
) -> Dict:
    """
    Parses a document or URL, optionally splitting it into chunks and using multiprocessing.

    Args:
        path (str): The file path or URL.
        parser_type (Union[str, ParserType], optional): Parser type ("LLM_PARSE", "STATIC_PARSE", or "AUTO").
        pages_per_split (int, optional): Number of pages per split for chunking.
        max_processes (int, optional): Maximum number of processes for parallel processing.
        **kwargs: Additional arguments for the parser.
            docx_pdf_engine (str): DOCX-to-PDF engine: "libreoffice" (default) or
                "word". Requires LibreOffice or Microsoft Word respectively.
            ghost (bool | dict): Opt-in stealth/agentic "ghost" browsing for URLs.
                ``True`` enables stealth + reliable JS rendering using sensible
                defaults; a dict overrides any GhostConfig field, e.g.
                ``{"wait_until": "networkidle", "auto_scroll": True,
                "headless": False, "navigate": True,
                "nav_instruction": "open the pricing tab", "nav_model": "gpt-4o"}``.
                To attach to an already-running real browser (e.g. Chrome started
                with ``--remote-debugging-port``) over CDP — reusing its profile,
                cookies and logged-in sessions — set ``LEXOID_CDP_URL`` to its
                remote-debugging endpoint, or pass ``{"cdp_url": "http://localhost:9222"}``.
                A persistent profile is used when ``LEXOID_GHOST_PROFILE_DIR`` /
                ``{"user_data_dir": ...}`` is set. Requires the optional
                ``patchright`` package for the strongest anti-bot stealth; falls
                back gracefully otherwise. Locally launched Chromium browsers
                require an environment that supports Chromium sandboxing.

    Returns:
        Dict: Dictionary containing:
            - raw: Full markdown content as string
            - segments: List of dictionaries with metadata and content
            - title: Title of the document
            - url: URL if applicable
            - parent_title: Title of parent doc if recursively parsed
            - recursive_docs: List of dictionaries for recursively parsed documents
            - token_usage: Dictionary containing token usage statistics
    """
    kwargs["title"] = os.path.basename(path)
    kwargs["pages_per_split_"] = pages_per_split
    as_pdf = kwargs.get("as_pdf", False)
    depth = kwargs.get("depth", 1)

    if type(parser_type) is str:
        parser_type = ParserType[parser_type]
    if (
        parser_type == ParserType.LLM_PARSE
        and kwargs.get("api_provider") == "ollama"
        and max_processes != 1
    ):
        logger.warning(
            "Ollama local inference does not support Lexoid multiprocess fanout well. "
            "Forcing max_processes=1."
        )
        max_processes = 1
    if (
        path.lower().endswith((".doc", ".docx"))
        and parser_type != ParserType.STATIC_PARSE
    ):
        as_pdf = True
    if path.lower().endswith(".xlsx") and parser_type == ParserType.LLM_PARSE:
        logger.warning("LLM_PARSE does not support .xlsx files. Using STATIC_PARSE.")
        parser_type = ParserType.STATIC_PARSE
    if path.lower().endswith(".pptx") and parser_type == ParserType.LLM_PARSE:
        logger.warning("LLM_PARSE does not support .pptx files. Using STATIC_PARSE.")
        parser_type = ParserType.STATIC_PARSE

    with tempfile.TemporaryDirectory() as temp_dir:
        kwargs["temp_dir"] = temp_dir
        if path.startswith(("http://", "https://")):
            kwargs["url"] = path
            ghost_opts = kwargs.get("ghost")
            download_dir = kwargs.get("save_dir", os.path.join(temp_dir, "downloads/"))
            os.makedirs(download_dir, exist_ok=True)
            if is_supported_url_file_type(path):
                path = download_file(path, download_dir)
            elif as_pdf:
                soup = get_webpage_soup(path, ghost_opts=ghost_opts)
                kwargs["title"] = str(soup.title).strip() if soup.title else "Untitled"
                pdf_filename = kwargs.get("save_filename", f"webpage_{int(time())}.pdf")
                if not pdf_filename.endswith(".pdf"):
                    pdf_filename += ".pdf"
                pdf_path = os.path.join(download_dir, pdf_filename)
                logger.debug("Converting webpage to PDF...")
                path = convert_to_pdf(path, pdf_path)
            else:
                logger.debug(
                    "Parsing webpage without converting to PDF with recursive reading"
                )
                return recursive_read_html(path, depth, ghost_opts=ghost_opts)

        assert is_supported_file_type(path), (
            f"Unsupported file type {os.path.splitext(path)[1]}"
        )

        if "image" in get_file_type(path):
            # Resize image if too large
            max_dimension = kwargs.get(
                "max_image_dimension", DEFAULT_MAX_IMAGE_DIMENSION
            )
            path = resize_image_if_needed(
                path, max_dimension=max_dimension, tmpdir=temp_dir
            )

        if as_pdf and not path.lower().endswith(".pdf"):
            pdf_path = os.path.join(temp_dir, "converted.pdf")
            logger.debug("Converting file to PDF")
            path = convert_to_pdf(
                path,
                pdf_path,
                docx_pdf_engine=kwargs.get("docx_pdf_engine", "libreoffice"),
            )

        if "page_nums" in kwargs and path.lower().endswith(".pdf"):
            sub_pdf_dir = os.path.join(temp_dir, "sub_pdfs")
            os.makedirs(sub_pdf_dir, exist_ok=True)
            sub_pdf_path = os.path.join(sub_pdf_dir, f"{os.path.basename(path)}")
            path = create_sub_pdf(path, sub_pdf_path, kwargs["page_nums"])

        if not path.lower().endswith(".pdf"):
            kwargs["split"] = False
            result = parse_chunk_list([path], parser_type, kwargs)
        else:
            kwargs["split"] = True
            split_dir = os.path.join(temp_dir, "splits/")
            os.makedirs(split_dir, exist_ok=True)
            split_pdf(path, split_dir, pages_per_split)
            split_files = sorted(glob(os.path.join(split_dir, "*.pdf")))

            chunk_size = max(1, len(split_files) // max_processes)
            file_chunks = [
                split_files[i : i + chunk_size]
                for i in range(0, len(split_files), chunk_size)
            ]

            process_args = [(chunk, parser_type, kwargs) for chunk in file_chunks]

            if max_processes == 1 or len(file_chunks) == 1:
                chunk_results = [parse_chunk_list(*args) for args in process_args]
            else:
                with ProcessPoolExecutor(max_workers=max_processes) as executor:
                    chunk_results = list(
                        executor.map(parse_chunk_list, *zip(*process_args))
                    )

            # Combine results from all chunks
            result = {
                "raw": "\n\n".join(r["raw"] for r in chunk_results),
                "segments": [seg for r in chunk_results for seg in r["segments"]],
                "title": kwargs["title"],
                "url": kwargs.get("url", ""),
                "parent_title": kwargs.get("parent_title", ""),
                "recursive_docs": [],
                "token_usage": {
                    "input": sum(r["token_usage"]["input"] for r in chunk_results),
                    "output": sum(r["token_usage"]["output"] for r in chunk_results),
                    "llm_page_count": sum(
                        r["token_usage"]["llm_page_count"] for r in chunk_results
                    ),
                    "total": sum(r["token_usage"]["total"] for r in chunk_results),
                },
                "parsers_used": [
                    parser
                    for r in chunk_results
                    for parser in r.get("parsers_used", [])
                ],
            }

        if "api_cost_mapping" in kwargs and "token_usage" in result:
            api_cost_mapping = kwargs["api_cost_mapping"]
            if isinstance(api_cost_mapping, dict):
                api_cost_mapping = api_cost_mapping
            elif isinstance(api_cost_mapping, str) and os.path.exists(api_cost_mapping):
                with open(api_cost_mapping, "r") as f:
                    api_cost_mapping = json.load(f)
            else:
                raise ValueError(f"Unsupported API cost value: {api_cost_mapping}.")

            cost_model = kwargs.get("model")
            if cost_model is None and "LLM_PARSE" in result.get("parsers_used", []):
                cost_model = get_default_llm_config()["model"]
            api_cost = api_cost_mapping.get(cost_model)
            if api_cost:
                token_usage = result["token_usage"]
                token_cost = {
                    "input": token_usage["input"] * api_cost["input"] / 1_000_000,
                    "input-image": api_cost.get("input-image", 0)
                    * token_usage.get("llm_page_count", 0),
                    "output": token_usage["output"] * api_cost["output"] / 1_000_000,
                }
                token_cost["total"] = (
                    token_cost["input"]
                    + token_cost["input-image"]
                    + token_cost["output"]
                )
                result["token_cost"] = token_cost

        if as_pdf:
            result["pdf_path"] = path

    if depth > 1:
        recursive_docs = []
        for segment in result["segments"]:
            urls = re.findall(
                r'https?://[^\s<>"\']+|www\.[^\s<>"\']+(?:\.[^\s<>"\']+)*',
                segment["content"],
            )
            for url in urls:
                if "](" in url:
                    url = url.split("](")[-1]
                logger.debug(f"Reading content from {url}")
                if not url.startswith("http"):
                    url = "https://" + url

                kwargs_cp = kwargs.copy()
                kwargs_cp["depth"] = depth - 1
                kwargs_cp["parent_title"] = result["title"]
                sub_doc = parse(
                    url,
                    parser_type=parser_type,
                    pages_per_split=pages_per_split,
                    max_processes=max_processes,
                    **kwargs_cp,
                )
                recursive_docs.append(sub_doc)

        result["recursive_docs"] = recursive_docs

    return result


def parse_with_schema(
    path: str,
    schema: Union[Dict, Type],
    api: Optional[str] = None,
    model: str = "gpt-4o-mini",
    example_schema: Optional[Dict] = None,
    alternate_keys: Optional[Dict] = None,
    fill_single_schema: bool = False,
    **kwargs,
) -> List[List[Dict]]:
    """
    Parses a PDF using an LLM to generate structured output conforming to a given JSON schema.

    Args:
        path (str): Path to the PDF file.
        schema (Union[Dict, Type]): JSON or Dataclass schema to which the parsed output should conform.
        api (str, optional): LLM API provider (One of "openai", "huggingface", "together", "openrouter", and "fireworks").
        model (str, optional): LLM model name.
        example_schema (Dict): JSON schema with filled example values.
        alternate_keys (Dict): JSON schema with alternate keys for the keys in the schema.
        **kwargs: Additional arguments for the parser (e.g.: temperature, max_tokens).

    Returns:
        List[Dict]: List of dictionaries, one for each page, each conforming to the provided schema.
    """
    if example_schema is None:
        example_schema = {}
    if alternate_keys is None:
        alternate_keys = {}
    if not api:
        api = get_api_provider_for_model(model)
        logger.debug(f"Using API provider: {api}")

    json_schema = convert_schema_to_dict(schema)

    system_prompt = f"""
        The output should be formatted as a JSON instance that conforms to the JSON schema below.

        As an example, for the schema {{
        "properties": {{
            "foo": {{
            "title": "Foo",
            "description": "a list of strings",
            "type": "array",
            "items": {{"type": "string"}}
            }}
        }},
        "required": ["foo"]
        }}, the object {{"foo": ["bar", "baz"]}} is valid. The object {{"properties": {{"foo": ["bar", "baz"]}}}} is not.

        Here is the output schema:
        {json.dumps(json_schema, indent=2)}
    """

    # Conditionally append example_schema section
    if example_schema:
        system_prompt += f"""

        Here is an example-filled schema to guide formatting:
        {json.dumps(example_schema, indent=2)}
        """

    # Conditionally append alternate_keys section
    if alternate_keys:
        system_prompt += f"""

        Here are alternate keys you may encounter while parsing:
        {json.dumps(alternate_keys, indent=2)}
        """

    system_prompt = textwrap.dedent(system_prompt)

    user_prompt = "You are an AI agent that parses documents and returns them in the specified JSON format. Please parse the document and return it in the required format."

    if fill_single_schema:
        if "api" in kwargs:
            del kwargs["api"]
        response = parse(
            path, parser_type=ParserType.LLM_PARSE, api=api, model=model, **kwargs
        )
        content = response["raw"]
        user_prompt += f"\n\nDocument content:\n<content>\n{content}\n</content>\n\nPlease parse the entire document and return a single JSON instance that conforms to the provided schema."
        resp_dict = create_response(
            api=api,
            model=model,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            temperature=kwargs.get("temperature", 0.0),
            max_tokens=kwargs.get("max_tokens", 1024),
            thinking_level=kwargs.get("thinking_level"),
            thinking=kwargs.get("thinking"),
            output_config=kwargs.get("output_config"),
        )
        response = resp_dict.get("response", "")
        response = response.split("```json")[-1].split("```")[0].strip()
        logger.debug(f"Processing document with response: {response}")
        return [json.loads(response)]

    responses = []
    images = convert_doc_to_base64_images(path)
    for i, (page_num, image) in enumerate(images):
        resp_dict = create_response(
            api=api,
            model=model,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            image_url=image,
            temperature=kwargs.get("temperature", 0.0),
            max_tokens=kwargs.get("max_tokens", 1024),
            thinking_level=kwargs.get("thinking_level"),
            thinking=kwargs.get("thinking"),
            output_config=kwargs.get("output_config"),
        )

        response = resp_dict.get("response", "")
        response = response.split("```json")[-1].split("```")[0].strip()
        logger.debug(f"Processing page {page_num + 1} with response: {response}")
        new_dict = json.loads(response)
        responses.append(new_dict)

    return responses


def parse_to_latex(
    path: str,
    api: Optional[str] = None,
    model: str = "gpt-4o-mini",
    **kwargs,
) -> str:
    if not api:
        api = get_api_provider_for_model(model)
        logger.debug(f"Using API provider: {api}")

    first_prompt = LATEX_FIRST_PAGE_PROMPT
    middle_prompt = LATEX_MIDDLE_PAGE_PROMPT
    last_prompt = LATEX_LAST_PAGE_PROMPT

    user_prompt = LATEX_USER_PROMPT

    responses = []
    images = convert_doc_to_base64_images(path)
    total_pages = len(images)

    if total_pages == 1:
        first_prompt += "\n\nWrite \\end{document} to close the document."
    else:
        first_prompt += "\n\nDo NOT write \\end{document} yet."

    for i, (page_num, image) in enumerate(images):
        if i == 0:
            system_prompt = first_prompt
        elif i == total_pages - 1:
            system_prompt = middle_prompt
        else:
            system_prompt = last_prompt

        resp_dict = create_response(
            api=api,
            model=model,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            image_url=image,
            temperature=kwargs.get("temperature", 0.0),
            max_tokens=kwargs.get("max_tokens", 1024),
            thinking_level=kwargs.get("thinking_level"),
            thinking=kwargs.get("thinking"),
            output_config=kwargs.get("output_config"),
        )
        response = resp_dict.get("response", "").strip()
        response = response.split("```latex")[-1].split("```")[0].strip()
        logger.debug(f"Processing page {page_num + 1} with response:\n{response}")
        responses.append(response)

    return "\n\n".join(responses)
