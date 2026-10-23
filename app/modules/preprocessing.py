from json import JSONDecoder
import difflib
import os
import random
import sys
import re
import time
from queue import Empty, Queue

# from concurrent.futures import ThreadPoolExecutor
from threading import Semaphore, Thread

import numpy as np
import pandas as pd
import pyreadstat

import streamlit as st
from streamlit.runtime.scriptrunner import add_script_run_ctx
# from streamlit.runtime.scriptrunner.script_run_context import get_script_run_ctx

from app.cloud import LLM
import google.cloud.logging
import logging

client = google.cloud.logging.Client()
client.setup_logging()

logger = logging.getLogger(__name__)
# Add console output
if not any(
    isinstance(handler, logging.StreamHandler)
    and getattr(handler, "stream", None) is sys.stdout
    for handler in logger.handlers
):
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    logger.addHandler(console_handler)


def _env_flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


LOG_LLM_IO = _env_flag("PREPROCESSING_LOG_LLM_IO", "true")


# Function to expand lists/tuples into columns
def expand_lists(row, max_len):
    if isinstance(row, (list, tuple)):
        return pd.Series(row)
    else:
        return pd.Series([np.nan] * max_len)


def format_time(seconds):
    hours, rem = divmod(seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{int(hours):02}:{int(minutes):02}:{int(seconds):02}"


# def extract_json_string(content: str) -> str:
#     """Extract JSON-like string from the content."""
#     start = content.find('{')
#     end = content.rfind('}')
#     if start != -1 and end != -1 and start <= end:
#         return content[start:end + 1]
#     return ''


def extract_json_string(text, decoder=JSONDecoder()):
    """Find JSON objects in text, and return a list of decoded JSON data

    Does not attempt to look for JSON arrays, text, or other JSON types outside
    of a parent JSON object.

    """
    pos = 0
    results = []
    while True:
        match = text.find("{", pos)
        if match == -1:
            break
        try:
            result, index = decoder.raw_decode(text[match:])
            results.append(result)
            pos = match + index
        except ValueError:
            pos = match + 1
    return results


# Custom sort function
def sort_key(item):
    parts = item.split("_")

    # Extract the prefix and number from the question code
    prefix_match = re.match(r"([A-Za-z]+)(\d+)", parts[0])
    if prefix_match:
        prefix = prefix_match.group(1)
        question_number = int(prefix_match.group(2))
    else:
        prefix = parts[0]
        question_number = 0  # Default if no number is found

    # Extract visit number if present
    visit_number = int(parts[1][1:]) if len(parts) > 1 and "V" in parts[1] else 0

    return (prefix, visit_number, question_number)


def reorder_columns(
    df: pd.DataFrame, db: pd.DataFrame, last_num_var=""
) -> pd.DataFrame:
    if last_num_var == "":
        last_num_var = db.columns[-1]
    new_columns = df.loc[:, last_num_var:].iloc[:, 1:].columns.to_list()
    new_columns = sorted(new_columns, key=sort_key)

    string_columns = df.select_dtypes(include=["object"]).columns.sort_values().tolist()
    string_columns = sorted(string_columns, key=sort_key)

    open_ended_code_columns = [
        column for column in new_columns if column not in string_columns
    ]

    df["ETIQUETAS"] = np.nan
    df["ABIERTAS"] = np.nan

    df = df[
        [column for column in db.columns.to_list() if column not in string_columns]
        + ["ABIERTAS"]
        + open_ended_code_columns
        + ["ETIQUETAS"]
        + string_columns
    ]

    return df


def get_string_columns(db: pd.DataFrame):
    db_string_df = db.select_dtypes(include=["object"])
    db_string_df = db_string_df[
        db_string_df.columns[db_string_df.columns.str.startswith(("P", "F"))]
    ]
    db_string_df = pd.concat([db[["Response_ID"]], db_string_df], axis=1)
    return db_string_df


def get_question_groups(question_prints: list[str], db_string_df: pd.DataFrame):
    question_groups = {}
    for question_print in question_prints:
        question_groups[question_print] = [
            column
            for column in db_string_df.columns
            if column.split("_")[0] == question_print
        ]

    return question_groups


def generate_open_ended_db(results: dict, temp_file_name_sav: str):
    dfs = {
        question: result["coding_results"]
        for question, result in results.items()
        if not result["coding_results"].empty
    }

    db: pd.DataFrame = pyreadstat.read_sav(
        temp_file_name_sav, apply_value_formats=False
    )[0]

    metadata = pyreadstat.read_sav(temp_file_name_sav, apply_value_formats=False)[1]

    db_string_df = get_string_columns(db)

    question_groups = get_question_groups(dfs.keys(), db_string_df)

    answers_df = transform_open_ended(question_groups, db_string_df)
    total_answers = pd.concat([df for df in answers_df.values()])

    df = pd.concat([df for df in dfs.values()]).dropna(how="all").reset_index(drop=True)

    df = df.merge(
        total_answers[["question_id-Response_ID", "answer"]],
        on="question_id-Response_ID",
        how="left",
    )

    df["question_code"] = df["question_id-Response_ID"].apply(lambda x: x.split("-")[0])
    df["Response_ID"] = df["question_id-Response_ID"].apply(lambda x: x.split("-")[1])
    df["question_code_number"] = df["question_code"].apply(
        lambda x: (
            int(x.split("_")[0][1:])
            if "." not in x.split("_")[0][1:]
            else float(x.split("_")[0][1:])
        )
    )
    df = df.sort_values(by="question_code_number").reset_index(drop=True)
    df["Response_ID"] = df["Response_ID"].astype(float)
    df = df.dropna(subset="answer").reset_index(drop=True)

    ordered_questions = df["question_code"].unique().tolist()

    df = (
        df.dropna(subset="codes")
        .drop_duplicates(subset=["question_code", "Response_ID"])
        .reset_index(drop=True)
    )

    pivoted_df = df.pivot(
        index="Response_ID", columns="question_code", values=["answer", "codes"]
    )

    answers: pd.DataFrame = pivoted_df["answer"][ordered_questions]
    answers_codes: pd.DataFrame = pivoted_df["codes"][ordered_questions]

    # Function to expand lists/tuples into columns
    def expand_lists(row, max_len):
        if isinstance(row, (list, tuple)):
            return pd.Series(row)
        else:
            return pd.Series([np.nan] * max_len)

    expanded_answers_codes_list = []

    for column in answers_codes:
        # Determine the maximum length of lists/tuples
        max_len = answers_codes[column].dropna().apply(len).max()

        # Apply the function and concatenate the results with the original dataframe
        expanded_cols = answers_codes[column].apply(expand_lists, max_len=max_len)
        expanded_cols.columns = [f"{column}A{i + 1}" for i in range(max_len)]
        expanded_answers_codes_list.append(expanded_cols)

    expanded_answers_codes = pd.concat(expanded_answers_codes_list, axis=1)

    transformed_df = answers.merge(
        expanded_answers_codes, left_index=True, right_index=True
    ).reset_index()

    final_df = db.merge(
        transformed_df, on="Response_ID", suffixes=["", "_right"], how="left"
    )
    final_df = final_df.drop(
        columns=[col for col in final_df.columns if col.endswith("_right")]
    )

    final_df = reorder_columns(final_df, db)
    return final_df, metadata


def transform_open_ended(question_groups: dict[str, list[str]], df: pd.DataFrame):
    df = df.astype(str)

    melted_df = df.melt(
        id_vars=[df.columns[0]],
        value_vars=df.columns[1:],
        var_name="question_id",
        value_name="answer",
    )

    melted_df = melted_df[melted_df["answer"] != ""].reset_index(drop=True)

    melted_df[f"{melted_df.columns[1]}-{melted_df.columns[0]}"] = (
        melted_df[melted_df.columns[1]] + "-" + melted_df[melted_df.columns[0]]
    )

    question_groups_dict = {}
    for _, question_group in question_groups.items():
        melted_question_groups = melted_df[
            melted_df[melted_df.columns[1]].isin(question_group)
        ]
        melted_question_groups = melted_question_groups[
            [f"{melted_df.columns[1]}-{melted_df.columns[0]}", melted_df.columns[2]]
        ]
        question_groups_dict["-".join(question_group)] = melted_question_groups

    return question_groups_dict


def calculate_timeout(num_answers, base_time=50, rate=2.25):
    """
    Calculate timeout based on the number of answers.

    :param num_answers: Number of answers to be processed.
    :param base_time: Base time in seconds (overhead), default is 50 seconds.
    :param rate: Time per answer in seconds, default is 2.25 seconds/answer.
    :return: Calculated timeout in seconds.
    """
    return base_time + (num_answers * rate)


def remove_chain_of_thought(text: str) -> str:
    """
    Removes <think>...</think> blocks from model output.
    Works even if there are multiple blocks.
    """
    if not text:
        return text

    # Remove everything between <think>...</think>
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)

    return cleaned.strip()


def fallback_nearest_code_mapping(
    question_answer_df: pd.DataFrame,
    code_book_df: pd.DataFrame,
) -> dict[str, list[int]]:
    coded: dict[str, list[int]] = {}

    if question_answer_df.empty or code_book_df.empty:
        return coded

    code_lookup = {
        str(row["code_text"]).strip().lower(): int(row["code_id"])
        for _, row in code_book_df.iterrows()
        if pd.notna(row["code_text"]) and pd.notna(row["code_id"])
    }

    if not code_lookup:
        return coded

    code_texts = list(code_lookup.keys())

    for _, row in question_answer_df.iterrows():
        question_response_id = row.get("question_id-Response_ID")
        answer = str(row.get("answer", "") or "").strip().lower()

        if not question_response_id:
            continue

        if not answer:
            coded[question_response_id] = []
            continue

        match = difflib.get_close_matches(answer, code_texts, n=1, cutoff=0.65)
        if not match:
            tokens = [token for token in re.split(r"\W+", answer) if len(token) >= 4]
            token_match = None
            for token in tokens:
                token_match = next(
                    (text for text in code_texts if token in text or text in token),
                    None,
                )
                if token_match:
                    break
            match = [token_match] if token_match else []

        if match:
            coded[question_response_id] = [code_lookup[match[0]]]
        else:
            coded[question_response_id] = []

    return coded


def _parse_coding_response(response) -> dict:
    content_type = response.headers.get("Content-Type", "")
    content = None

    if "application/json" in content_type.lower():
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except Exception:
            content = None
    if content is None:
        content = response.text or ""

    cleaned = (
        remove_chain_of_thought(content)
        .replace("json", "")
        .replace("\\n", "")
        .replace("\n", "")
        .replace("`", "")
        .replace("'", '"')
    )
    objects = extract_json_string(cleaned)
    return objects[0] if objects and isinstance(objects[0], dict) else {}


def code_missing_answers(
    model: LLM,
    system_prompt: str,
    prompt_template: str,
    survey_data: dict,
    codebook: dict,
    question: str,
) -> dict:
    max_retries = max(0, int(os.getenv("PREPROCESSING_MISSING_RETRIES", "2")))
    batch_size = max(1, int(os.getenv("PREPROCESSING_RETRY_BATCH_SIZE", "50")))
    recovered: dict = {}
    pending = dict(survey_data)

    for attempt in range(1, max_retries + 1):
        if not pending:
            break
        keys = list(pending.keys())
        for i in range(0, len(keys), batch_size):
            batch = {k: pending[k] for k in keys[i : i + batch_size]}
            user_prompt = (
                prompt_template.format(survey_data=batch, codebook=codebook)
                + f"\n\nThe survey data contains exactly {len(batch)} keys. "
                f"Your dictionary must contain exactly {len(batch)} keys."
            )
            try:
                response, _, _, _ = model.send(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    timeout=calculate_timeout(len(batch)),
                )
                if response.status_code != 200:
                    continue
                parsed = _parse_coding_response(response)
            except Exception:
                logger.exception(
                    "Retry for uncoded answers failed (question=%s, attempt=%s)",
                    question,
                    attempt,
                )
                continue

            for key, value in parsed.items():
                if key in batch and value:
                    recovered[key] = value if isinstance(value, list) else [value]

        pending = {k: v for k, v in pending.items() if k not in recovered}

    return recovered


def process_question(
    question: str,
    prompt_template: str,
    answers: dict,
    code_books: dict,
    model: LLM,
    ui_container,
    results: dict,
):
    def notify(level: str, message: str):
        if ui_container is not None:
            getattr(ui_container, level)(message)

    notify("info", f"Coding question: `{question}`")

    response_info = {
        "coding_results": pd.DataFrame(),
        "status_code": None,
        "elapsed_time": None,
        "usage": None,
        "retries": None,
        "model": None,
    }
    max_overload_retries = max(0, int(os.getenv("PREPROCESSING_UPSTREAM_RETRIES", "1")))
    overload_retry_count = 0
    overload_backoff_seconds = 1.0
    question_answer = None
    try:
        question_answer = [
            question_answer
            for question_answer in answers.keys()
            if question_answer.split("_")[0] == question
        ][0]
    except Exception as e:
        notify("error", f"Error in format question `{question}`: {e}")
        logger.exception("Error mapping question `%s` to answer group", question)
        response_info["error"] = str(e)
        return response_info

    if answers[question_answer].empty:
        notify("warning", f"No answers to code for question: `{question}`")
        return response_info

    system_prompt = """
        You are a highly skilled NLP model that classifies open ended survey answers into categories from a provided codebook.

        INPUT FORMAT RULES
        - The input consists of two parts: the survey data and the codebook.
        - Survey data: dictionary where keys are `question_id-Response_ID` and values are the survey answers.
        - Codebook: dictionary where keys are integer code IDs and values are code descriptions. It may be written in Spanish.
        - Answers may contain misspellings, variations or different letter case. Classify by closest meaning, content and semantics.

        OUTPUT FORMAT RULES
        - Respond ONLY with a valid Python dictionary parseable with ast.literal_eval().
        - No explanations, reasoning, comments, markdown, or text before/after the dictionary.
        - The output MUST contain exactly ONE entry per input key. The number of output keys MUST equal the number of input keys.
        - Each value is a non-empty list of INTEGER code IDs taken from the codebook keys (not strings, not descriptions).

        Example (numbers are code IDs):
        {
            "P1_1-101": [3],
            "P1_1-102": [1, 5]
        }

        KEY RULES
        - Copy keys EXACTLY, character by character. Never modify, translate, normalize, reorder, invent or remove keys.
        - Keys only contain the characters A-Z a-z 0-9 _ . -
        - Never output Chinese, full-width, accented or any non-ASCII characters in keys.

        CLASSIFICATION RULES
        - EVERY answer MUST receive at least one code. Never skip an answer and never return an empty list.
        - If several codes apply, return all of them in the list.
        - Only use code IDs that exist in the codebook.
        - If no category matches, use the code closest to "Incorrect mention", "Other", "None" or "Don't know" (e.g. "Otro", "Ninguno", "No sabe", "Mención incorrecta").
        - If the codebook has no such code, use the most semantically similar code anyway.
        - Gibberish, empty or irrelevant answers still need a code (apply the rule above).

        BEFORE RESPONDING
        - Verify that every input key appears exactly once in your output.

        REMEMBER
        Return ONLY the Python dictionary and NOTHING else.
    """

    survey_data_payload = {
        row["question_id-Response_ID"]: row["answer"]
        for _, row in answers[question_answer].iterrows()
    }
    codebook_payload = {
        row["code_id"]: row["code_text"] for _, row in code_books[question].iterrows()
    }

    user_prompt = prompt_template.format(
        survey_data=survey_data_payload,
        codebook=codebook_payload,
    )
    user_prompt += (
        f"\n\nThe survey data contains exactly {len(survey_data_payload)} keys. "
        f"Your dictionary must contain exactly {len(survey_data_payload)} keys."
    )
    timeout = calculate_timeout(len(answers[question_answer]))

    start_time = time.time()
    if LOG_LLM_IO:
        prompt_preview = user_prompt[:1000]
        logger.info(
            {
                "event": "llm_prompt",
                "question_id": question,
                "prompt_preview": prompt_preview,
                "prompt_size": len(user_prompt),
                "prompt_truncated": len(user_prompt) > len(prompt_preview),
            }
        )

    while True:
        try:
            response, transport_retries, model_source, model_used = model.send(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                timeout=timeout,
            )
            response_info["model"] = f"{model_source}:{model_used}"
        except Exception as e:
            logger.exception("Error in request for question `%s`", question)
            response_info["error"] = str(e)
            notify("error", f"Error in request for question `{question}`: {e}")
            return response_info

        response_content_type = response.headers.get("Content-Type", "")
        response_body = response.text or ""
        response_body_preview = response_body[:500]
        is_html_response = "application/json" not in response_content_type.lower()
        response_body_lower = response_body.lower()
        is_upstream_transient = any(
            marker in response_body_lower
            for marker in (
                "unconditional drop overload",
                "no healthy upstream",
                "upstream connect error",
                "upstream request timeout",
                "temporarily unavailable",
            )
        )

        if (
            is_html_response
            and is_upstream_transient
            and overload_retry_count < max_overload_retries
        ):
            overload_retry_count += 1
            sleep_seconds = overload_backoff_seconds + random.uniform(0, 0.5)
            logger.warning(
                "Transient upstream response for question `%s` (retry=%s/%s, status=%s, content_type=%s, sleep=%.2fs)",
                question,
                overload_retry_count,
                max_overload_retries,
                response.status_code,
                response_content_type,
                sleep_seconds,
            )
            time.sleep(sleep_seconds)
            overload_backoff_seconds *= 2
            continue

        retries = transport_retries + overload_retry_count
        break

    end_time = time.time()
    elapsed_time = end_time - start_time

    formatted_time = format_time(elapsed_time)

    response_info["status_code"] = response.status_code
    response_info["retries"] = retries
    response_info["elapsed_time"] = formatted_time

    response_body_preview = (response.text or "")[:500]
    response_content_type = response.headers.get("Content-Type", "")

    if response.status_code != 200:
        logger.error(
            "Non-200 LLM response for question `%s` (status=%s, content_type=%s, body_preview=%s)",
            question,
            response.status_code,
            response_content_type,
            response_body_preview,
        )
        notify(
            "error",
            f"Model response unsuccessfull for question: `{question}` with status code {response.status_code}. Body preview: {response_body_preview}",
        )
        response_info["usage"] = None
        response_info["error"] = (
            f"Non-200 response: {response.status_code}. "
            f"content_type={response_content_type}"
        )
        response_info["coding_results_raw"] = response_body_preview
        return response_info

    response_info["usage"] = None
    response_json = None
    response_content = None
    raw_response_body = response.text or ""

    if "application/json" in response_content_type.lower():
        try:
            response_json = response.json()
            response_info["usage"] = response_json.get("usage")
            response_content = response_json["choices"][0]["message"]["content"]
        except Exception:
            logger.warning(
                "JSON response could not be decoded with expected schema for question `%s`; trying raw-body fallback",
                question,
            )
    else:
        logger.warning(
            "Unexpected content type for question `%s` (content_type=%s); trying raw-body fallback",
            question,
            response_content_type,
        )

    if response_content is None:
        try:
            extracted_objects = extract_json_string(raw_response_body)
            if extracted_objects:
                first_object = extracted_objects[0]
                if (
                    isinstance(first_object, dict)
                    and "choices" in first_object
                    and first_object["choices"]
                ):
                    response_info["usage"] = first_object.get("usage")
                    response_content = first_object["choices"][0]["message"]["content"]
                else:
                    response_content = str(first_object)
            else:
                response_content = raw_response_body
        except Exception as e:
            logger.exception(
                "Error extracting fallback response body for question `%s`",
                question,
            )
            notify(
                "error", f"Error decoding model response for question `{question}`: {e}"
            )
            response_info["error"] = str(e)
            response_info["coding_results_raw"] = response_body_preview
            return response_info

    response_content_cleaned = remove_chain_of_thought(response_content)

    if "no healthy upstream" in response_content_cleaned.lower():
        if max_overload_retries > 0:
            response_info["error"] = "Transient upstream response: no healthy upstream"
            response_info["coding_results_raw"] = response_content_cleaned[:500]
            logger.error(
                "Upstream returned no healthy upstream after retries for question `%s`",
                question,
            )
            return response_info

        fallback_codes = fallback_nearest_code_mapping(
            answers[question_answer], code_books[question]
        )
        fallback_df = pd.DataFrame(
            {
                "question_id-Response_ID": fallback_codes.keys(),
                "codes": fallback_codes.values(),
            }
        )
        fallback_df = fallback_df[fallback_df["codes"].map(bool)].reset_index(drop=True)

        if fallback_df.empty:
            response_info["error"] = (
                "Fallback local coding produced no confident matches"
            )
            response_info["coding_results_raw"] = response_content_cleaned[:500]
            logger.error(
                "Fallback local coding failed for question `%s` after upstream no healthy upstream",
                question,
            )
            return response_info

        response_info["warning"] = (
            "Used local fallback coding due to upstream no healthy upstream"
        )
        response_info["coding_results"] = fallback_df
        logger.warning(
            "Applied local fallback coding for question `%s` (rows=%s)",
            question,
            len(fallback_df),
        )
        notify(
            "warning",
            f"Question `{question}` coded with local fallback due to transient upstream issue",
        )
        return response_info

    coding_dict = (
        response_content_cleaned.replace("json", "")
        .replace("\\n", "")
        .replace("\n", "")
        .replace("`", "")
        .replace("'", '"')
    )

    try:
        # Extract and validate the JSON string
        coding_result = extract_json_string(coding_dict)[0]

        if not coding_result:
            print(f"Failed to extract JSON for question {question}")
            response_info["error"] = "Failed to extract valid JSON"
            response_info["coding_results_raw"] = coding_dict
            # ui_container.write(response_info['coding_results_raw'])
            return response_info

    except Exception as e:
        response_info["coding_results_raw"] = coding_dict
        # with open(f"coding_dict_raw_{question}.txt", "w") as file:
        #     file.write(coding_dict)
        notify(
            "error",
            f"Error parsing Llama response to JSON for question `{question}`: {e}",
        )
        logger.error(
            "Error parsing coding dict for question `%s` (content_preview=%s)",
            question,
            coding_dict[:500],
        )
        return response_info

    expected_keys = set(answers[question_answer]["question_id-Response_ID"].tolist())

    # Empty values count as uncoded
    coding_result = {
        k: v for k, v in coding_result.items() if v is not None and v != [] and v != ""
    }
    returned_keys = set(coding_result.keys())
    matched_keys = expected_keys.intersection(returned_keys)

    if not matched_keys:
        response_info["error"] = "No valid identifiers matched expected survey keys"
        response_info["coding_results_raw"] = str(coding_result)[:1000]
        logger.error(
            "No matching keys for question `%s` (expected_count=%s, returned_count=%s, returned_preview=%s)",
            question,
            len(expected_keys),
            len(returned_keys),
            str(list(returned_keys)[:10]),
        )
        return response_info

    uncoded = expected_keys.difference(matched_keys)
    if uncoded:
        logger.warning(
            "Question `%s`: %s/%s answers uncoded, retrying",
            question,
            len(uncoded),
            len(expected_keys),
        )
        recovered = code_missing_answers(
            model,
            system_prompt,
            prompt_template,
            {k: survey_data_payload[k] for k in uncoded},
            codebook_payload,
            question,
        )
        coding_result.update(recovered)
        returned_keys = set(coding_result.keys())
        matched_keys = expected_keys.intersection(returned_keys)

    unexpected_keys = returned_keys.difference(expected_keys)
    missing_keys = expected_keys.difference(returned_keys)

    if unexpected_keys or missing_keys:
        logger.warning(
            "Partial key match for question `%s` (matched=%s, missing=%s, unexpected=%s)",
            question,
            len(matched_keys),
            len(missing_keys),
            len(unexpected_keys),
        )
        response_info["warning"] = (
            f"Partial key match: matched={len(matched_keys)}, "
            f"missing={len(missing_keys)}, unexpected={len(unexpected_keys)}"
        )

    coding_result = {key: coding_result[key] for key in matched_keys}

    if LOG_LLM_IO:
        response_preview = str(coding_result)[:1000]
        logger.info(
            {
                "event": "llm_response",
                "question_id": question,
                "response_preview": response_preview,
                "response_size": len(str(coding_result)),
                "response_truncated": len(str(coding_result)) > len(response_preview),
            }
        )

    coding_df = pd.DataFrame(
        {
            "question_id-Response_ID": coding_result.keys(),
            "codes": coding_result.values(),
        }
    )

    # Check if the column 'A' is of type int
    if pd.api.types.is_integer_dtype(coding_df["codes"]):
        # Replace each integer in the column with a list containing that integer
        coding_df["codes"] = coding_df["codes"].apply(lambda x: [x])

    response_info["coding_results"] = coding_df

    results[question] = response_info

    notify("success", f"Model response successfull for question: `{question}`")


def preprocessing(temp_file_name_xlsx: str, temp_file_name_sav: str):
    code_books = pd.read_excel(temp_file_name_xlsx, sheet_name=None)
    questions = list(code_books.keys())

    db: pd.DataFrame = pyreadstat.read_sav(
        temp_file_name_sav, apply_value_formats=False
    )[0]

    db_string_df = get_string_columns(db)

    question_groups = get_question_groups(questions, db_string_df)

    answers = transform_open_ended(question_groups, db_string_df)

    for question, code_book in code_books.items():
        code_book = code_book[code_book.columns[:2]]
        code_book = code_book[
            code_book.iloc[:, 0].astype(str).str.strip().str.isdigit()
        ].reset_index(drop=True)
        code_book.columns = ["code_id", "code_text"]
        code_book["code_id"] = code_book["code_id"].astype(int)
        code_book["code_text"] = code_book["code_text"].str.strip()

        code_books[question] = code_book

    prompt_template = """
        I want you to classify the following survey answers into one or more of the codebook categories.

        Survey Data:
        {survey_data}

        Codebook:
        {codebook}

        Return the classification result as a JSON object where each survey answer is matched with the most appropriate code(s) in a list from the codebook based on the content of the answer. Ensure that the output contains only the JSON result and no additional text or characters outside the JSONs curly braces.
    """

    model = LLM()
    max_parallel_questions = max(
        1, int(os.getenv("PREPROCESSING_MAX_PARALLEL_QUESTIONS", "4"))
    )
    question_semaphore = Semaphore(max_parallel_questions)

    results = {}

    threads = []
    completion_queue: Queue = Queue()
    status_containers = {}
    for question in questions:
        status_containers[question] = st.empty()
        status_containers[question].info(f"Coding question: `{question}`")

        def run_question(question: str):
            with question_semaphore:
                response_info = process_question(
                    question,
                    prompt_template,
                    answers,
                    code_books,
                    model,
                    None,
                    results,
                )
                if isinstance(response_info, dict):
                    results[question] = response_info
                completion_queue.put(question)

        t = Thread(
            target=run_question,
            args=(question,),
        )
        add_script_run_ctx(t)  # Necessary for Streamlit to track the thread context
        threads.append(t)
        try:
            t.start()
            # time.sleep(0.5)
        except Exception as e:
            st.error(f"Question {question} generated an exception: {e}")
            raise ValueError(f"Question {question} generated an exception: {e}")
    completed_questions = set()
    total_questions = len(questions)

    while len(completed_questions) < total_questions:
        try:
            question = completion_queue.get(timeout=0.2)
        except Empty:
            continue

        if question in completed_questions:
            continue

        completed_questions.add(question)

        response_info = results.get(question, {})
        error = response_info.get("error") if isinstance(response_info, dict) else None
        warning = (
            response_info.get("warning") if isinstance(response_info, dict) else None
        )
        coding_results_df = (
            response_info.get("coding_results")
            if isinstance(response_info, dict)
            else pd.DataFrame()
        )
        if error:
            status_containers[question].error(
                f"Question `{question}` finished with error: {error}"
            )
        elif isinstance(coding_results_df, pd.DataFrame) and coding_results_df.empty:
            status_containers[question].warning(
                f"Question `{question}` produced no coding rows"
            )
        elif warning:
            status_containers[question].warning(
                f"Question `{question}` coded with warning: {warning}"
            )
        else:
            status_containers[question].success(
                f"Question `{question}` coded successfully"
            )

    for t in threads:
        t.join()

    return results
