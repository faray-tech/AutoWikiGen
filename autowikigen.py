import tkinter as tk
from tkinter import ttk
import inspect
import os
import threading
import time
import json
import html
import queue
import re

# --- GLOBALS FOR ETA ---
avg_time_subtopic = 1.2
avg_time_extract = 4.0
branching_factor = 8
progress_bars = []
progress_labels = []
is_paused = False
is_stopped = False

# --- GLOBALS FOR PARALLEL SLOTS ---
max_parallel = 1
slot_pool = queue.Queue()   # holds free slot indices for workers
slots = []                  # per-slot state dicts
slot_labels = []            # per-slot tk.Label widgets
slots_lock = threading.Lock()
state_lock = threading.Lock()
slot_default_bg = "#d9d9d9"
slots_frame = None
tokens_generated = 0
run_start_time = None
current_iterations = 0
stats_active = False

# --- PROVIDER FIELD LAYOUT ---
PROVIDER_FIELDS = {
    "oobabooga":     [("Oobabooga URL:", "url")],
    "oobabooga_new": [("Oobabooga URL:", "url")],
    "openai":        [("OpenAI model:", "model"), ("OpenAI API KEY:", "key")],
    "vllm":          [("vLLM URL:", "url"), ("vLLM model:", "model")],
    "llamacpp":      [("llama.cpp URL:", "url")],
}

provider_values = {
    "oobabooga":     {"url": "127.0.0.1:5000"},
    "oobabooga_new": {"url": "127.0.0.1:5000"},
    "openai":        {"model": "gpt-4.1-mini", "key": "insert your api key here"},
    "vllm":          {"url": "127.0.0.1:8000", "model": "model name"},
    "llamacpp":      {"url": "127.0.0.1:9931"},
}

wiki = {}
topicwiki = {}
subtopic_parents = {}
node_layers = {}
resolved_layers = set()
resolved_edges = {}
default_root_topics = ["Linguistics", "Mathematics", "Physics", "Chemistry", "Philosophy",
                       "Biology", "History", "Computer Science", "Economics", "Psychology"]
current_prompt = ""
filename = "wiki.txt"
temp_filename = "wikitempdata.txt"
settings_filename = "wikisettings.txt"
debug = True

def stash_provider_values(mode):
    # Copy the currently visible entries back into the store for `mode`
    fields = PROVIDER_FIELDS[mode]
    provider_values[mode][fields[0][1]] = entry_field1.get()
    if len(fields) > 1:
        provider_values[mode][fields[1][1]] = entry_field2.get()

def apply_provider_values(mode):
    # Relabel + refill the shared rows for `mode`, hide row 2 if unused
    fields = PROVIDER_FIELDS[mode]
    label_field1.config(text=fields[0][0])
    entry_field1.delete(0, tk.END)
    entry_field1.insert(0, provider_values[mode].get(fields[0][1], ""))
    if len(fields) > 1:
        label_field2.config(text=fields[1][0])
        entry_field2.delete(0, tk.END)
        entry_field2.insert(0, provider_values[mode].get(fields[1][1], ""))
        label_field2.grid()
        entry_field2.grid()
    else:
        label_field2.grid_remove()
        entry_field2.grid_remove()

def _lerp_channel(a, b, t):
    return int(a + (b - a) * t)

def slot_color(elapsed):
    # UI-friendly green -> yellow (0-4s) -> orange (4-10s) -> red (>10s)
    green = (46, 204, 113)
    yellow = (241, 196, 15)
    orange = (230, 126, 34)
    red = (231, 76, 60)
    if elapsed >= 35.0:
        rgb = red
    elif elapsed >= 12.0:
        t = (elapsed - 12.0) / 23.0
        rgb = tuple(_lerp_channel(yellow[i], orange[i], t) for i in range(3))
    else:
        t = max(elapsed, 0.0) / 12.0
        rgb = tuple(_lerp_channel(green[i], yellow[i], t) for i in range(3))
    return "#%02x%02x%02x" % rgb

def setup_slots_grid(n):
    # Rebuild the grid so it matches the number of parallel requests
    global slot_default_bg
    for w in slots_frame.winfo_children():
        w.destroy()
    slot_labels.clear()
    slot_default_bg = gui.cget("bg")
    cols = n if n < 8 else 8
    new_slots = []
    for i in range(n):
        lbl = tk.Label(slots_frame, text="·", width=10, relief="ridge", bg=slot_default_bg)
        lbl.grid(row=i // cols, column=i % cols, padx=2, pady=2, sticky="ew")
        slot_labels.append(lbl)
        new_slots.append({"state": "idle", "start": 0.0, "tokens": 0, "streaming": False})
    with slots_lock:
        slots.clear()
        slots.extend(new_slots)
    while not slot_pool.empty():
        try:
            slot_pool.get_nowait()
        except queue.Empty:
            break
    for i in range(n):
        slot_pool.put(i)

def slot_start(slot, streaming):
    with slots_lock:
        if slot < len(slots):
            slots[slot]["state"] = "running"
            slots[slot]["start"] = time.time()
            slots[slot]["tokens"] = 0
            slots[slot]["streaming"] = streaming

def slot_add_chunk(slot):
    global tokens_generated
    with slots_lock:
        tokens_generated += 1
        if slot < len(slots):
            slots[slot]["tokens"] += 1

def slot_finish(slot):
    with slots_lock:
        if slot < len(slots):
            slots[slot]["state"] = "idle"
    def reset():
        if slot < len(slot_labels):
            slot_labels[slot].config(text="·", bg=slot_default_bg)
    try:
        gui.after(0, reset)
    except Exception:
        pass

def reset_stats():
    global tokens_generated, run_start_time, current_iterations, stats_active
    tokens_generated = 0
    current_iterations = 0
    run_start_time = time.time()
    stats_active = True

def stop_stats():
    global stats_active
    stats_active = False

def provider_supports_streaming():
    # All providers stream except the old Oobabooga API
    return inference_mode.get() != "oobabooga"

def bump_iteration_count():
    global current_iterations
    current_iterations += 1

def format_stats_text():
    if provider_supports_streaming() and run_start_time is not None:
        elapsed = time.time() - run_start_time
        tps = tokens_generated / elapsed if elapsed > 0 else 0.0
        return f"Iterations: {current_iterations} | Tokens per sec: {tps:.1f}"
    return f"Iterations: {current_iterations}"

def refresh_stats_label():
    if not stats_active:
        return  # Frozen after the run ends so the tps value doesn't decay
    try:
        label_info.config(text=format_stats_text())
    except Exception:
        pass

def refresh_slot_grid():
    # Runs on the GUI thread, updates text + color for all running slots
    now = time.time()
    with slots_lock:
        snapshot = [(i, dict(s)) for i, s in enumerate(slots)]
    for i, s in snapshot:
        if s["state"] != "running" or i >= len(slot_labels):
            continue
        elapsed = now - s["start"]
        if s["streaming"]:
            text = str(s["tokens"])          # chunks/tokens generated so far
        else:
            text = f"{elapsed:.2f}s"         # running time for non-streaming
        slot_labels[i].config(text=text, bg=slot_color(elapsed))

def slot_updater_loop():
    while True:
        time.sleep(0.15)
        try:
            gui.after(0, refresh_slot_grid)
            gui.after(0, refresh_stats_label)
        except Exception:
            return

def run_parallel_batch(task_fns, layer, start_count, total, total_layers):
    """Continuous batching: up to max_parallel tasks run at once, each with its
    own display slot. Blocks until all tasks are done (never mixes layers/modes)."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not task_fns:
        gui.after(0, lambda: update_progress_ui(layer, start_count, total))
        return

    def wrapped(fn):
        slot = slot_pool.get()
        try:
            return fn(slot)
        finally:
            slot_pool.put(slot)

    done = {"n": start_count}
    with ThreadPoolExecutor(max_workers=max_parallel) as ex:
        futures = [ex.submit(wrapped, fn) for fn in task_fns]
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as e:
                if debug:
                    print("Worker error:", e)
            with state_lock:
                done["n"] += 1
                c = done["n"]
            gui.after(0, lambda c=c: update_progress_ui(layer, c, total))
            gui.after(0, lambda c=c: update_eta_ui(layer, total_layers, c, total))

def infer_prompt(prompt, slot=0, max_tokens=None):
    mode = inference_mode.get()
    is_short_answer = (
        prompt.startswith("Explain what an expert should know about")
        or prompt.startswith("Resolve a subtopic naming conflict")
    )

    if mode == "oobabooga":
        try:
            import requests
        except ImportError:
            print("Requests package not found. Make sure it's installed.")
            return ""

        HOST = provider_values["oobabooga"]["url"]
        URI = f'http://{HOST}/api/v1/generate'

        # This prompt is optimised for Mistral-Instruct-7B-v0.2
        # If you use a different model, the prompt may need to be adjusted
        if is_short_answer:
            prompt_oobabooga = "<s> [INST] (User) " + prompt + "[/INST]\n(Bot)\nAnswer:"
        else:
            prompt_oobabooga = "<s> [INST] (User) " + prompt + "[/INST]\n(Bot)"

        request = {
            'prompt': prompt_oobabooga,
            'preset': "LLaMA-Precise",
            'max_new_tokens': 640,
            'repetition_penalty_range': 0,
            'encoder_repetition_penalty': 1.0,
            'min_length': 1,
            'do_sample': True,
            'seed': -1,
            'add_bos_token': True,
            'ban_eos_token': False,
            'stopping_strings': []
        }

        if debug:
            print(prompt)
        full_text = ""
        slot_start(slot, streaming=data["stream"])
        try:
            try:
                response = requests.post(URI, headers=headers, json=data,
                                         stream=data["stream"], timeout=120, verify=False)
            except OSError:
                print("Error: Could not reach " + mode + " Server.")
                return ""
            if response.status_code != 200:
                print("Error: Server returned status", response.status_code)
                return ""
            if data["stream"]:
                for raw in response.iter_lines(decode_unicode=True):
                    if is_stopped:
                        break
                    if not raw or not raw.startswith("data:"):
                        continue
                    payload = raw[len("data:"):].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)["choices"][0].get("text", "")
                    except (ValueError, KeyError, IndexError):
                        continue
                    if chunk:
                        full_text += chunk
                        slot_add_chunk(slot)
            else:
                try:
                    result = response.json()
                    full_text = result["choices"][0].get("text", "")
                except (ValueError, KeyError, IndexError):
                    print("Error: Could not parse server response.")
                    return ""
                # Keep the token counter honest without streaming:
                # vLLM/llama.cpp report completion_tokens in "usage"
                usage = result.get("usage", {}) if isinstance(result, dict) else {}
                for _ in range(usage.get("completion_tokens", 1)):
                    slot_add_chunk(slot)
            if debug:
                print(full_text)
            return full_text
        finally:
            slot_finish(slot)

    elif mode in ("oobabooga_new", "vllm", "llamacpp"):
        # Unified OpenAI-compatible completions endpoint with SSE streaming
        try:
            import requests
        except ImportError:
            print("Requests package not found. Make sure it's installed.")
            return ""

        if mode == "oobabooga_new":
            HOST = provider_values["oobabooga_new"]["url"]
        elif mode == "vllm":
            HOST = provider_values["vllm"]["url"]
        else:
            HOST = provider_values["llamacpp"]["url"]
        URI = f'http://{HOST}/v1/completions'

        if is_short_answer:
            prompt_fmt = "<s> [INST] (User) " + prompt + "[/INST]\n(Bot)\nAnswer:"
        else:
            prompt_fmt = "<s> [INST] (User) " + prompt + "[/INST]\n(Bot)"

        headers = {"Content-Type": "application/json"}

        default_max_tokens = 200 if mode == "oobabooga_new" else 1000
        data = {
            "prompt": prompt_fmt,
            "max_tokens": max_tokens if max_tokens is not None else default_max_tokens,
            "temperature": 0.7 if mode == "oobabooga_new" else 0.2,
            "stream": False,
        }
        if mode == "vllm":
            data["model"] = provider_values["vllm"]["model"]
        if mode == "oobabooga_new":
            data["top_p"] = 0.9
            data["seed"] = 10

        if debug:
            print(prompt)
        full_text = ""
        slot_start(slot, streaming=data["stream"])
        
        try:
            try:
                response = requests.post(URI, headers=headers, json=data,
                                         stream=data["stream"], timeout=120, verify=False)
            except OSError:
                print("Error: Could not reach " + mode + " Server.")
                return ""
            if response.status_code != 200:
                print("Error: Server returned status", response.status_code)
                return ""
                
            if data["stream"]:
                for raw in response.iter_lines(decode_unicode=True):
                    if is_stopped:
                        break
                    if not raw or not raw.startswith("data:"):
                        continue
                    payload = raw[len("data:"):].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload)["choices"][0].get("text", "")
                    except (ValueError, KeyError, IndexError):
                        continue
                    if chunk:
                        full_text += chunk
                        slot_add_chunk(slot)
            else:
                try:
                    result = response.json()
                    full_text = result["choices"][0].get("text", "")
                except (ValueError, KeyError, IndexError):
                    print("Error: Could not parse server response.")
                    return ""
                # Keep the token counter honest without streaming
                usage = result.get("usage", {}) if isinstance(result, dict) else {}
                for _ in range(usage.get("completion_tokens", 1)):
                    slot_add_chunk(slot)
                    
            if debug:
                print(full_text)
            return full_text
        finally:
            slot_finish(slot)

    else:
        try:
            import openai
        except ImportError:
            print("openai package not found. Make sure it's installed.")
            return ""

        openai.api_key = provider_values["openai"]["key"]
        if debug:
            print(prompt)

        # PATCH: Toggle this to True if you want streaming for OpenAI
        is_streaming = False 

        full_response = ""
        
        # PATCH: Pass the variable so the UI knows to show seconds when False
        slot_start(slot, streaming=is_streaming)
        
        try:
            if is_streaming:
                stream = openai.chat.completions.create(
                    model=provider_values["openai"]["model"],
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=max_tokens,
                    stream=True,
                )
                for part in stream:
                    if is_stopped:
                        break
                    chunk = part.choices[0].delta.content or ""
                    if chunk:
                        full_response += chunk
                        slot_add_chunk(slot)
            else:
                response = openai.chat.completions.create(
                    model=provider_values["openai"]["model"],
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=max_tokens,
                    stream=False,
                )
                full_response = response.choices[0].message.content or ""
                # Add chunks to keep token stats somewhat honest
                if hasattr(response, 'usage') and response.usage:
                    for _ in range(response.usage.completion_tokens):
                        slot_add_chunk(slot)
        finally:
            slot_finish(slot)
        return full_response

def toggle_pause():
    global is_paused
    is_paused = not is_paused
    if is_paused:
        button_pause.config(text="Resume")
        label_current_task.config(text="Current task: PAUSED")
    else:
        button_pause.config(text="Pause")
        label_current_task.config(text="Current task: Resuming...")

def stop_generation():
    global is_stopped
    is_stopped = True
    label_current_task.config(text="Current task: STOPPING...")

def reset_buttons():
    button_pause.grid_remove()
    button_stop.grid_remove()
    button_go.grid()
    button_go.config(state=tk.NORMAL)

def check_state():
    """Blocks the thread if paused, returns True if stopped."""
    while is_paused and not is_stopped:
        time.sleep(0.5)
    return is_stopped

def empty_file():
    with open(filename, 'w', encoding='utf-8') as file:
        file.write("")

def print_to_file(wikidicts):
    with open(filename, 'w', encoding='utf-8', errors='ignore') as file:
        for wikidict in wikidicts:
            for key, value in wikidict.items():
                string = key + "--- " + value + "\n\n"
                file.write(string)
    gui.after(0, lambda: label_info.config(text="Output saved to " + filename))


def setup_progress_bars(num_layers):
    for widget in progress_frame.winfo_children():
        widget.destroy()
    progress_bars.clear()
    progress_labels.clear()

    # Pad index 0 with None so that layer numbers match list indices
    progress_bars.append(None)
    progress_labels.append(None)

    for i in range(1, num_layers + 1):
        lbl = tk.Label(progress_frame, text=f"Layer {i}: Pending")
        lbl.grid(row=i, column=0, sticky="w")
        pb = ttk.Progressbar(progress_frame, orient="horizontal", length=200, mode="determinate")
        pb.grid(row=i, column=1, padx=5, pady=2, sticky="ew")
        progress_labels.append(lbl)
        progress_bars.append(pb)

    progress_frame.columnconfigure(1, weight=1)


def update_progress_ui(layer, current, total):
    if layer == 0:
        return  # Skip updating UI for Layer 0

    if layer < len(progress_bars) and progress_bars[layer] is not None:
        pb = progress_bars[layer]
        lbl = progress_labels[layer]
        pb['maximum'] = total
        pb['value'] = current
        lbl.config(text=f"Layer {layer}: {current}/{total}")


def update_averages(task_type, elapsed, num_generated=0):
    global avg_time_subtopic, avg_time_extract, branching_factor
    if task_type == "extract":
        avg_time_extract = (avg_time_extract * 4 + elapsed) / 5
    else:
        avg_time_subtopic = (avg_time_subtopic * 4 + elapsed) / 5
        if num_generated > 0:
            branching_factor = (branching_factor * 4 + num_generated) / 5


def update_eta_ui(current_layer, total_layers, current_idx, total_in_layer):
    est_subtopic_tasks = 0
    est_extract_tasks = 0

    if current_layer == 0:
        # Exclude layer 0. Predict layers 1 to total_layers based on 1 root topic.
        current_branch_count = 1 * branching_factor
        if total_layers > 0:
            for l in range(1, total_layers):
                est_subtopic_tasks += current_branch_count
                current_branch_count *= branching_factor
            est_extract_tasks += current_branch_count
    else:
        remaining_in_current = total_in_layer - current_idx
        if current_layer == total_layers:
            est_extract_tasks += remaining_in_current
        else:
            est_subtopic_tasks += remaining_in_current
            current_branch_count = remaining_in_current
            for l in range(current_layer + 1, total_layers):
                current_branch_count *= branching_factor
                est_subtopic_tasks += current_branch_count
            est_extract_tasks += current_branch_count * branching_factor

    total_seconds = (est_subtopic_tasks * avg_time_subtopic) + (est_extract_tasks * avg_time_extract)
    remaining_tasks = est_subtopic_tasks + est_extract_tasks
    effective_parallel = min(max_parallel, max(1, remaining_tasks))
    total_seconds /= effective_parallel

    hours = int(total_seconds // 3600)
    minutes = int((total_seconds % 3600) // 60)

    if hours > 0:
        eta_str = f"{hours} hours {minutes} minutes"
    elif minutes > 0:
        eta_str = f"{minutes} minutes"
    else:
        eta_str = "< 1 minute"

    label_eta.config(text=f"Estimated time remaining: {eta_str}")

def save_temp_data(topic, layers, topicwiki, wiki, subtopics):
    state = {
        "topic": topic,
        "layers": layers,
        "topicwiki": topicwiki,
        "wiki": wiki,
        "subtopics": subtopics,
        "parents": subtopic_parents,
        "node_layers": node_layers,
        "resolved_layers": sorted(resolved_layers),
        "resolved_edges": resolved_edges,
    }
    try:
        with open(temp_filename, 'w', encoding='utf-8') as f:
            json.dump(state, f)
    except Exception as e:
        if debug: print(f"Failed to save temp data: {e}")

def load_temp_data(topic, layers):
    if os.path.exists(temp_filename):
        try:
            with open(temp_filename, 'r', encoding='utf-8') as f:
                state = json.load(f)
            # Only resume if the main topic and layer count match
            if state.get("topic") == topic and state.get("layers") == layers:
                return (
                    state.get("topicwiki", {}),
                    state.get("wiki", {}),
                    state.get("subtopics", []),
                    state.get("parents", {}),
                    state.get("node_layers", {}),
                    state.get("resolved_layers", []),
                    state.get("resolved_edges", {}),
                )
        except Exception as e:
            if debug: print(f"Failed to load temp data: {e}")
    return None

def lint_markdown(text):
    if not text:
        return ""

    def fix_inline_markdown(line):
        # Protect inline `code` spans while cleaning emphasis markers outside code
        code_spans = []
        if "```" not in line and "`" in line:
            bt_parts = line.split("`")
            if len(bt_parts) % 2 == 0:
                # Odd number of backticks: drop the last stray backtick
                line = "`".join(bt_parts[:-1]) + bt_parts[-1]
            def stash_code(m):
                idx = len(code_spans)
                code_spans.append(m.group(0))
                return f"\x00CODE{idx}\x00"
            line = re.sub(r"`[^`]+`", stash_code, line)

        # Fix spaces inside **bold** pairs and drop stray unclosed **
        if "**" in line:
            parts = line.split("**")
            num_markers = len(parts) - 1
            out = [parts[0]]
            pair_end = num_markers if num_markers % 2 == 0 else num_markers - 1
            idx = 1
            while idx < pair_end:
                inner = parts[idx].strip()
                after = parts[idx + 1]
                if inner:
                    lead = " " if (parts[idx][:1].isspace() and out[-1] and not out[-1][-1:].isspace() and out[-1][-1:] not in "([{\"'") else ""
                    trail = " " if (parts[idx][-1:].isspace() and after and not after[:1].isspace() and after[:1] not in ".,;:!?)]}\"'") else ""
                    out.append(lead + "**" + inner + "**" + trail)
                out.append(after)
                idx += 2
            if num_markers % 2 == 1:
                # Preserve literal ` ** ` (e.g. math exponentiation), drop unclosed emphasis `**`
                if out[-1].endswith(" ") and parts[-1].startswith(" "):
                    out.append("**" + parts[-1])
                else:
                    out.append(parts[-1])
            line = "".join(out)

        for idx, span in enumerate(code_spans):
            line = line.replace(f"\x00CODE{idx}\x00", span)
        return line

    text = text.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = text.split("\n")

    processed = []
    in_fence = False
    fence_char = ""
    in_list = False

    for raw_line in raw_lines:
        stripped_right = raw_line.rstrip()

        fence_match = re.match(r"^\s*(```+|~~~+)(.*)$", stripped_right)
        if fence_match:
            marker = fence_match.group(1)
            info = fence_match.group(2).strip()
            if not in_fence:
                if processed and processed[-1][0] != "blank":
                    processed.append(("blank", ""))
                in_fence = True
                fence_char = marker[0] * max(3, len(marker))
                processed.append(("fence", fence_char + (info if info else "")))
                in_list = False
            elif marker[0] == fence_char[0] and len(marker) >= len(fence_char):
                processed.append(("fence", fence_char))
                in_fence = False
                fence_char = ""
            else:
                processed.append(("code", stripped_right))
            continue

        if in_fence:
            processed.append(("code", stripped_right))
            continue

        if stripped_right.strip() == "":
            processed.append(("blank", ""))
            continue

        if re.match(r"^\s*(?:-\s*-\s*-[-\s]*|\*\s*\*\s*\*[\*\s]*|_\s*_\s*_[_\s]*)$", stripped_right):
            if processed and processed[-1][0] != "blank":
                processed.append(("blank", ""))
            processed.append(("hr", "---"))
            processed.append(("blank", ""))
            in_list = False
            continue

        heading_match = re.match(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", stripped_right)
        if not heading_match:
            heading_match = re.match(r"^\s{0,3}(#{2,6})([^\s#].*?)\s*#*\s*$", stripped_right)
        if heading_match:
            hashes = heading_match.group(1)
            htext = fix_inline_markdown(heading_match.group(2).strip())
            if htext:
                if processed and processed[-1][0] != "blank":
                    processed.append(("blank", ""))
                processed.append(("heading", f"{hashes} {htext}"))
                processed.append(("blank", ""))
                in_list = False
                continue

        list_match = re.match(r"^(\s*)([-+*•]|\d+[.)])\s+(.*)$", stripped_right)
        if list_match:
            indent_raw, marker, item_text = list_match.groups()
            indent_spaces = len(indent_raw.expandtabs(4))
            level = 0 if indent_spaces <= 1 else max(1, (indent_spaces + 1) // 3)
            norm_indent = "    " * level
            if marker in "-+*•":
                norm_marker = "-"
            else:
                num = re.match(r"\d+", marker).group(0)
                norm_marker = f"{num}."
            cleaned_item = fix_inline_markdown(item_text.strip())
            if not in_list and processed and processed[-1][0] != "blank":
                processed.append(("blank", ""))
            processed.append(("list", f"{norm_indent}{norm_marker} {cleaned_item}"))
            in_list = True
            continue

        bq_match = re.match(r"^\s*>\s?(.*)$", stripped_right)
        if bq_match:
            if in_list and processed and processed[-1][0] != "blank":
                processed.append(("blank", ""))
            in_list = False
            processed.append(("blockquote", "> " + fix_inline_markdown(bq_match.group(1).strip())))
            continue

        if stripped_right.lstrip().startswith("|") and "|" in stripped_right.lstrip()[1:]:
            if in_list and processed and processed[-1][0] != "blank":
                processed.append(("blank", ""))
            in_list = False
            processed.append(("table", stripped_right.strip()))
            continue

        indent_spaces = len(stripped_right) - len(stripped_right.lstrip(" \t"))
        if in_list and indent_spaces >= 2 and processed and processed[-1][0] == "list":
            processed.append(("list_cont", "    " + fix_inline_markdown(stripped_right.strip())))
            continue

        if in_list and processed and processed[-1][0] != "blank":
            processed.append(("blank", ""))
        in_list = False
        processed.append(("para", fix_inline_markdown(stripped_right.lstrip())))

    if in_fence:
        processed.append(("fence", fence_char))

    out_lines = []
    for kind, content in processed:
        if kind == "blank":
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
        else:
            out_lines.append(content)
    while out_lines and out_lines[-1] == "":
        out_lines.pop()
    return "\n".join(out_lines)


def render_markdown_html(text):
    cleaned = lint_markdown(text)
    if not cleaned:
        return ""

    def shift_headings_html(rendered):
        def repl(m):
            slash, lvl = m.group(1), int(m.group(2))
            new_lvl = min(6, lvl + 2)
            return f"<{slash}h{new_lvl}>"
        return re.sub(r"<(/?)h([1-6])>", repl, rendered)

    try:
        from markdown_it import MarkdownIt
        md = MarkdownIt("commonmark", {"html": False, "breaks": True})
        for plugin in ("table", "strikethrough"):
            try:
                md.enable(plugin)
            except Exception:
                pass
        return shift_headings_html(md.render(cleaned).strip())
    except ImportError:
        pass

    try:
        import markdown as py_md
        safe_src = re.sub(r"<(?![/!]?[a-zA-Z])", "&lt;", html.escape(cleaned, quote=False))
        rendered = py_md.markdown(safe_src, extensions=["fenced_code", "tables", "sane_lists", "nl2br"])
        return shift_headings_html(rendered.strip())
    except ImportError:
        pass

    def inline_md_fallback(chunk):
        escaped = html.escape(chunk, quote=False)
        escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
        escaped = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', escaped)
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", escaped)
        escaped = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"<em>\1</em>", escaped)
        return escaped

    blocks = []
    lines = cleaned.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if line == "":
            i += 1
            continue
        if line.startswith("```") or line.startswith("~~~"):
            fence = line[:3]
            i += 1
            code_lines = []
            while i < len(lines) and not lines[i].startswith(fence):
                code_lines.append(html.escape(lines[i], quote=False))
                i += 1
            i += 1
            blocks.append("<pre><code>" + "\n".join(code_lines) + "</code></pre>")
            continue
        hm = re.match(r"^(#{1,6})\s+(.*)$", line)
        if hm:
            lvl = min(6, len(hm.group(1)) + 2)
            blocks.append(f"<h{lvl}>{inline_md_fallback(hm.group(2))}</h{lvl}>")
            i += 1
            continue
        if line == "---":
            blocks.append("<hr>")
            i += 1
            continue
        lm = re.match(r"^(\s*)(-|\d+\.)\s+(.*)$", line)
        if lm:
            tag = "ul" if lm.group(2) == "-" else "ol"
            items = []
            while i < len(lines):
                lm2 = re.match(r"^(\s*)(-|\d+\.)\s+(.*)$", lines[i])
                if not lm2:
                    break
                items.append("<li>" + inline_md_fallback(lm2.group(3)) + "</li>")
                i += 1
            blocks.append(f"<{tag}>\n" + "\n".join(items) + f"\n</{tag}>")
            continue
        para_lines = []
        while i < len(lines) and lines[i] != "" and not re.match(r"^(?:#{1,6}\s|```|~~~|---$|\s*(?:-|\d+\.)\s)", lines[i]):
            para_lines.append(inline_md_fallback(lines[i]))
            i += 1
        blocks.append("<p>" + "<br>\n".join(para_lines) + "</p>")
    return "\n".join(blocks)


def clean_subtopic_name(name):
    if name is None:
        return ""
    s = name.strip()
    if not s:
        return ""
    s = re.sub(r"^\s*(?:answer|subtopics|topics|keywords|here\s+(?:is|are)[^:\n]{0,40})\s*:\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^\s*(?:[-+*•]|\d+[.)])\s+", "", s)
    s = re.sub(r"^\s*#{1,6}\s+", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
        s = re.sub(r"__([^_]+)__", r"\1", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)
        s = re.sub(r"~~([^~]+)~~", r"\1", s)
        s = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", s)
        s = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", s)
    s = s.replace("**", "").replace("~~", "").replace("`", "")
    if ": " in s:
        head, tail = s.split(": ", 1)
        if head.strip() and len(tail.split()) >= 5:
            s = head.strip()
    s = re.sub(r"\s+", " ", s).strip()
    while len(s) >= 2 and ((s[0] == s[-1] and s[0] in "\"'") or (s[0] == "“" and s[-1] == "”") or (s[0] == "‘" and s[-1] == "’")):
        s = s[1:-1].strip()
    s = re.sub(r"^and\s+", "", s)
    while s and s[-1] in ".,;: \t\r\n":
        s = s[:-1].strip()
    while len(s) >= 2 and ((s[0] == s[-1] and s[0] in "\"'") or (s[0] == "“" and s[-1] == "”")):
        s = s[1:-1].strip()
    while s and s[-1] in ".,;: \t\r\n":
        s = s[:-1].strip()
    if s.lower() in ("", "etc", "and so on", "none", "n/a"):
        return ""
    return s


def sanitize_folder_name(name):
    # Make folder name safe
    cleaned = ""
    for char in name.strip():
        if char.isalnum() or char in "-_":
            cleaned += char
        else:
            cleaned += "_"
    cleaned = cleaned.strip("_")
    if cleaned == "":
        cleaned = "page"
    return cleaned

def base_topic_name(name):
    if not name:
        return ""
    s = name.strip()
    m = re.match(r"^(.+?)\s*\([^()]+\)\s*$", s)
    if m and m.group(1).strip():
        return m.group(1).strip()
    return s


def has_topic_qualifier(name):
    if not name:
        return False
    return bool(re.match(r"^.+?\s*\([^()]+\)\s*$", name.strip()))


def extract_topic_qualifier(name):
    if not name:
        return ""
    m = re.match(r"^(.+?)\s*\(([^()]+)\)\s*$", name.strip())
    return m.group(2).strip() if m else ""


def format_parent_qualifier(parent_name):
    if not parent_name:
        return ""
    p = parent_name.strip()
    m = re.match(r"^(.+?)\s*\(([^()]+)\)\s*$", p)
    if m:
        return f"{m.group(1).strip()} - {m.group(2).strip()}"
    return p


def normalize_conflict_key(name):
    base = base_topic_name(name)
    if not base:
        return ""
    return re.sub(r"\s+", " ", base).strip().lower()


def is_self_subtopic(parent_name, subtopic_name):
    if not parent_name or not subtopic_name:
        return False
    p_clean = re.sub(r"\s+", " ", parent_name).strip().lower()
    s_clean = re.sub(r"\s+", " ", subtopic_name).strip().lower()
    if p_clean == s_clean:
        return True
    p_key = normalize_conflict_key(parent_name)
    s_key = normalize_conflict_key(subtopic_name)
    return bool(p_key and p_key == s_key)


def get_subtopic_list(entry, parent_name=None):
    # Parse and clean the stored or newly generated subtopic string
    if not entry:
        return []
    text = entry
    if text.startswith("Subtopics:"):
        text = text[len("Subtopics:"):].lstrip()
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []

    blocks = re.split(r"\n\s*\n", text)
    first_block = blocks[0].strip()
    if "," in first_block:
        raw_items = []
        for line in first_block.split("\n"):
            line_s = line.strip()
            if not line_s:
                continue
            if raw_items and re.match(r"^(?:note|remember|please|these|in summary)\b", line_s, flags=re.IGNORECASE):
                break
            raw_items.extend(line_s.split(","))
    elif any(re.match(r"^\s*(?:[-+*•]|\d+[.)])\s+", ln) for ln in text.split("\n")):
        raw_items = [ln for ln in text.split("\n") if re.match(r"^\s*(?:[-+*•]|\d+[.)])\s+", ln)]
    elif ";" in first_block:
        raw_items = first_block.split(";")
    else:
        raw_items = first_block.split(",")

    result = []
    seen_keys = set()
    for item in raw_items:
        cleaned = clean_subtopic_name(item)
        if not cleaned:
            continue
        if parent_name and is_self_subtopic(parent_name, cleaned):
            continue
        dedup_key = re.sub(r"\s+", " ", cleaned).strip().lower()
        if dedup_key not in seen_keys:
            seen_keys.add(dedup_key)
            result.append(cleaned)
    return result

def write_html_page(folder, title, body):
    if not os.path.exists(folder):
        os.makedirs(folder)
    page = "<!DOCTYPE html>\n"
    page += "<html>\n<head>\n<meta charset=\"utf-8\">\n"
    page += "<title>" + html.escape(title) + "</title>\n"
    page += "<style>\n"
    page += "ul, ol { margin-left: 0; padding-left: 0; list-style-position: inside; }\n"
    page += "li > ul, li > ol { margin-top: 0; margin-bottom: 1em; }\n"
    page += "li:last-child > ul:last-child, li:last-child > ol:last-child { margin-bottom: 0; }\n"
    page += "li > p { display: inline; margin: 0; }\n"
    page += "li > p + p::before, :not(li) > ul > li:not(:last-child) > p:last-child::after, :not(li) > ol > li:not(:last-child) > p:last-child::after { content: \"\"; display: block; height: 1em; }\n"
    page += "</style>\n"
    page += "</head>\n<body>\n"
    page += body
    page += "\n</body>\n</html>"
    with open(os.path.join(folder, "index.html"), "w", encoding="utf-8") as file:
        file.write(page)

def generate_html_wiki(topic, layers):
    root_folder = "wiki"
    if not os.path.exists(root_folder):
        os.makedirs(root_folder)

    no_topic = topic is None or topic.strip() == ""
    if not no_topic:
        topic = topic.strip()

    topicwiki_ci = {}
    for k in topicwiki:
        topicwiki_ci.setdefault(k.lower(), k)
    wiki_ci = {}
    for k in wiki:
        wiki_ci.setdefault(k.lower(), k)

    def resolve_topicwiki_key(name):
        if name in topicwiki:
            return name
        return topicwiki_ci.get(name.lower())

    def resolve_wiki_key(name):
        if name in wiki:
            return name
        return wiki_ci.get(name.lower())

    # --- Pass 1: BFS to assign every topic its *shallowest* layer depth. ---
    # The LLM output is a graph, not a tree: identical subtopic names appear
    # under many parents and cycles are common. Rendering every path through
    # that graph (the old behavior) caused the combinatorial folder explosion.
    depth_of = {}
    frontier = []
    if no_topic:
        for child in default_root_topics:
            if child not in depth_of:
                depth_of[child] = 0
                frontier.append(child)
    else:
        depth_of[topic] = 0
        frontier.append(topic)

    while frontier:
        current = frontier.pop(0)
        d = depth_of[current]
        tw_key = resolve_topicwiki_key(current)
        if d >= layers or tw_key is None:
            continue
        for child in get_subtopic_list(topicwiki[tw_key], current):
            child_tw = resolve_topicwiki_key(child)
            if child_tw is not None and child_tw != current and child_tw not in depth_of:
                depth_of[child_tw] = d + 1
                frontier.append(child_tw)

    # --- Pass 2a: Pre-assign folder locations so cross-references anywhere in
    # the graph can link via relative paths to the rendered topic page. ---
    folder_of = {}
    direct_subfolders = {}

    def plan_page(current, folder):
        if current in folder_of:
            return
        folder_of[current] = folder
        direct_subfolders[current] = {}
        depth = depth_of.get(current, 0)
        tw_key = resolve_topicwiki_key(current)
        if depth < layers and tw_key is not None:
            used_names = []
            for child in get_subtopic_list(topicwiki[tw_key], current):
                child_tw = resolve_topicwiki_key(child)
                if child_tw is not None and child_tw != current:
                    if child_tw in folder_of or depth_of.get(child_tw, layers + 1) != depth + 1:
                        continue
                    subfolder = sanitize_folder_name(child_tw)
                    count = 1
                    while subfolder in used_names:
                        count += 1
                        subfolder = sanitize_folder_name(child_tw) + "_" + str(count)
                    used_names.append(subfolder)
                    direct_subfolders[current][child_tw] = subfolder
                    plan_page(child_tw, os.path.join(folder, subfolder))

    root_subfolders = {}
    if no_topic:
        used_names = []
        for child in default_root_topics:
            if child in folder_of:
                continue
            subfolder = sanitize_folder_name(child)
            count = 1
            while subfolder in used_names:
                count += 1
                subfolder = sanitize_folder_name(child) + "_" + str(count)
            used_names.append(subfolder)
            root_subfolders[child] = subfolder
            plan_page(child, os.path.join(root_folder, subfolder))
    else:
        plan_page(topic, root_folder)

    # --- Pass 2b: render each topic exactly once, expanding only edges that
    # go strictly one layer deeper and linking cross-references relatively. ---
    built = set()

    def build_page(current, folder, has_parent):
        if current in built:
            return
        built.add(current)
        depth = depth_of.get(current, 0)

        body = "<h1>" + html.escape(current) + "</h1>\n"
        if has_parent:
            body += "<p><a href=\"../index.html\">Back</a></p>\n"
        w_key = resolve_wiki_key(current)
        if w_key is not None:
            rendered = render_markdown_html(wiki[w_key])
            if rendered:
                body += rendered + "\n"

        tw_key = resolve_topicwiki_key(current)
        if depth < layers and tw_key is not None:
            for child in get_subtopic_list(topicwiki[tw_key], current):
                child_tw = resolve_topicwiki_key(child)
                if child_tw is not None and child_tw in folder_of:
                    if child_tw == current:
                        continue
                    subfolder = direct_subfolders.get(current, {}).get(child_tw)
                    if subfolder is not None:
                        body += "<p><a href=\"" + subfolder + "/index.html\">" + html.escape(child) + "</a></p>\n"
                        build_page(child_tw, os.path.join(folder, subfolder), True)
                    else:
                        rel = os.path.relpath(folder_of[child_tw], folder).replace("\\", "/")
                        if rel == ".":
                            continue
                        href = rel + "/index.html"
                        body += "<p><a href=\"" + href + "\">" + html.escape(child) + "</a></p>\n"
                else:
                    child_w = resolve_wiki_key(child)
                    if child_w is not None:
                        # Final layer explanations become rendered HTML sections
                        body += "<h2>" + html.escape(child) + "</h2>\n"
                        rendered_child = render_markdown_html(wiki[child_w])
                        if rendered_child:
                            body += rendered_child + "\n"
        write_html_page(folder, current, body)

    if no_topic:
        body = "<h1>Index</h1>\n"
        for child, subfolder in root_subfolders.items():
            body += "<p><a href=\"" + subfolder + "/index.html\">" + html.escape(child) + "</a></p>\n"
            build_page(child, os.path.join(root_folder, subfolder), True)
        write_html_page(root_folder, "Index", body)
    else:
        build_page(topic, root_folder, False)

    gui.after(0, lambda: label_info.config(text="Html wiki saved to wiki folder"))
    if debug:
        print("--Generated html wiki--")

def resolve_context(item, root_topic, no_topic):
    """Return the topic from two layers up (the grandparent) as context.
    Layer 0-2 fall back to the root topic, in no-topic mode they fall back
    to the parent (e.g. 'Linguistics') or 'General knowledge'."""
    parent = subtopic_parents.get(item)
    grandparent = subtopic_parents.get(parent) if parent else None
    if grandparent and grandparent != "General knowledge":
        return grandparent
    if parent and parent != "General knowledge":
        return parent
    if no_topic:
        return "General knowledge"
    return root_topic

MAX_EMPTY_RETRIES = 3

def filter_candidates_by_surrounding_layers(candidates, current_layer, max_candidates=10):
    """Limit conflict candidates to at most max_candidates by omitting deeper
    layers (> current_layer, deepest first) before omitting upper layers
    (< current_layer, farthest/rootward first)."""
    if len(candidates) <= max_candidates:
        return list(candidates)

    by_layer = {}
    for c in candidates:
        lvl = c.get("layer", 0)
        by_layer.setdefault(lvl, []).append(c)

    deeper_layers = sorted((lvl for lvl in by_layer if lvl > current_layer), reverse=True)
    upper_layers = sorted(lvl for lvl in by_layer if lvl < current_layer)
    removal_order = deeper_layers + upper_layers

    kept_layers = set(by_layer.keys())
    total = len(candidates)
    for lvl in removal_order:
        if total <= max_candidates:
            break
        lvl_count = len(by_layer[lvl])
        if total - lvl_count <= 0:
            break
        kept_layers.remove(lvl)
        total -= lvl_count

    filtered = [c for c in candidates if c.get("layer", 0) in kept_layers]
    if len(filtered) > max_candidates:
        filtered = filtered[:max_candidates]
    return filtered


def parse_conflict_response(raw_resp, shown_candidates, new_disambiguated):
    if not raw_resp:
        return None
    lines = [ln.strip() for ln in raw_resp.replace("\r\n", "\n").replace("\r", "\n").split("\n") if ln.strip()]
    if not lines:
        return None

    first = lines[0]
    first = re.sub(r"^\s*(?:answer|choice|output|result)\s*:\s*", "", first, flags=re.IGNORECASE).strip()
    first = re.sub(r"^\s*[-+*•]\s+", "", first).strip()
    first = first.replace("**", "").replace("`", "").strip()
    while len(first) >= 2 and ((first[0] == first[-1] and first[0] in "\"'") or (first[0] == "“" and first[-1] == "”")):
        first = first[1:-1].strip()
    while first and first[-1] in ".,;:! \t":
        first = first[:-1].strip()
    while len(first) >= 2 and ((first[0] == first[-1] and first[0] in "\"'") or (first[0] == "“" and first[-1] == "”")):
        first = first[1:-1].strip()

    # Strip echoed "(under ...)" hint if the model copied it from an unqualified candidate
    first_no_under = re.sub(r"\s*\(under\s+[^()]+\)\s*$", "", first, flags=re.IGNORECASE).strip()
    if not first_no_under:
        return None

    if first_no_under.lower() == new_disambiguated.lower():
        return ("new", new_disambiguated)

    new_qual = extract_topic_qualifier(new_disambiguated).lower()
    resp_qual = extract_topic_qualifier(first_no_under).lower()
    if (
        new_qual
        and resp_qual == new_qual
        and normalize_conflict_key(first_no_under) == normalize_conflict_key(new_disambiguated)
    ):
        return ("new", new_disambiguated)

    for c in shown_candidates:
        c_name = c["name"]
        if first_no_under.lower() == c_name.lower() or first.lower() == c_name.lower():
            return ("link", c_name)
        if not c.get("qualified") and c.get("parent"):
            alt_qual = f"{base_topic_name(c_name)} ({format_parent_qualifier(c['parent'])})"
            if first_no_under.lower() == alt_qual.lower():
                return ("link", c_name)

    low_full = first.lower()
    if new_disambiguated.lower() in low_full:
        return ("new", new_disambiguated)

    matched = [c["name"] for c in shown_candidates if c["name"].lower() in low_full]
    if matched:
        matched.sort(key=len, reverse=True)
        return ("link", matched[0])

    return None


def resolve_single_conflict(raw_name, parent_topic, candidates, current_layer, root_topic, no_topic, slot=0):
    """Query the LLM to either link to an existing explanation or create
    '%explanation_name% (%subtopic%)'. Returns None if stopped."""
    start_t = time.time()
    if check_state():
        return None

    base_raw = base_topic_name(raw_name) or raw_name.strip()
    parent_qual = format_parent_qualifier(parent_topic)
    new_disambiguated = f"{base_raw} ({parent_qual})" if parent_qual else base_raw

    for c in candidates:
        if c["name"].lower() == new_disambiguated.lower():
            return ("link", c["name"])

    shown_candidates = filter_candidates_by_surrounding_layers(candidates, current_layer, max_candidates=10)
    display_items = []
    for c in shown_candidates:
        c_name = c["name"]
        if c.get("qualified") or has_topic_qualifier(c_name):
            display_items.append(c_name)
        elif c.get("parent") and c["parent"] != "General knowledge":
            display_items.append(f"{c_name} (under {c['parent']})")
        else:
            display_items.append(c_name)

    root_label = "General knowledge" if no_topic else root_topic
    cand_str = ", ".join(display_items)
    prompt = (
        f"Resolve a subtopic naming conflict in a wiki about {root_label}.\n"
        f'Subtopic: "{base_raw}" under "{parent_topic}"\n'
        f"Existing explanations: {cand_str}\n"
        f'If "{base_raw}" under "{parent_topic}" is the same topic as one of the existing explanations, '
        f"output that existing explanation name. "
        f'If it needs a separate explanation specific to "{parent_topic}", output "{new_disambiguated}".\n'
        f"Only output the name without any notes or explanations.\n"
        f'Example 1: Subtopic "VLAN" under "Switches", Existing explanations: VLAN (under Routers)\n'
        f"Answer: VLAN\n"
        f'Example 2: Subtopic "Kernel" under "CUDA", Existing explanations: Kernel (Windows), Kernel (Linux)\n'
        f"Answer: Kernel (CUDA)"
    )

    decision = None
    for attempt in range(MAX_EMPTY_RETRIES + 1):
        if check_state():
            return None
        raw_resp = infer_prompt(prompt, slot, max_tokens=64)
        if check_state():
            return None
        decision = parse_conflict_response(raw_resp, shown_candidates, new_disambiguated)
        if decision is not None:
            break
        if attempt < MAX_EMPTY_RETRIES:
            if debug:
                print(f"Unrecognized conflict response for {raw_name!r} under {parent_topic!r}, retrying...")
            time.sleep(0.25)

    if decision is None:
        decision = ("new", new_disambiguated)

    elapsed = time.time() - start_t
    update_averages("subtopic", elapsed, 0)
    return decision


def generate_subtopics(item, context, slot=0, record_parents=True):
    # Returns None when the user stopped the run
    start_t = time.time()
    if check_state(): return None
    if context is None or context == "":
        prompt_subtopics = """Explain what an expert should know about [[topic]]. Your answer should be a list of words separated by commas. Do not use lists.
Example: What should I know about networking?
Answer: VLAN, Wi-Fi, Standards, NAT, Norms, ACLs, Switches, Routers, Firewalls, Access Points, Bluetooth, Frequency Bands.
Remember to use less than 10 words."""
        prompt_str = prompt_subtopics.replace("[[topic]]", item)
    else:
        prompt_subtopics = """Explain what an expert should know about [[subtopic]] in the context of [[topic]]. Your answer should be a list of words separated by commas. Do not use lists.
Example: What should I know about networking in the context of IT?
Answer: VLAN, Wi-Fi, Standards, NAT, Norms, ACLs, Switches, Routers, Firewalls, Access Points, Bluetooth, Frequency Bands.
Remember to use less than 10 words."""
        prompt_str = prompt_subtopics.replace("[[subtopic]]", item).replace("[[topic]]", context)

    new_subs = []
    for attempt in range(MAX_EMPTY_RETRIES + 1):
        if check_state(): return None
        current_subtopics = infer_prompt(prompt_str, slot)
        if check_state(): return None
        new_subs = get_subtopic_list(current_subtopics, item)
        if new_subs:
            break
        if attempt < MAX_EMPTY_RETRIES:
            if debug:
                print(f"Empty subtopics for {item!r} on attempt {attempt + 1}/{MAX_EMPTY_RETRIES + 1}, retrying...")
            time.sleep(0.25)

    with state_lock:
        topicwiki[item] = "Subtopics: " + ", ".join(new_subs)
        if record_parents:
            for cleaned in new_subs:
                if cleaned not in subtopic_parents:
                    subtopic_parents[cleaned] = item

    elapsed = time.time() - start_t
    update_averages("subtopic", elapsed, len(new_subs))
    return new_subs

def generate_explanation(item, context, slot=0):
    # Returns False when the user stopped the run
    start_t = time.time()
    if check_state(): return False

    def is_complete_text(text):
        if not text or len(text) < 40:
            return False
        tail = text.rstrip()
        return tail[-1] in ".!?\"')]*`"

    def trim_to_boundary(text, limit):
        if len(text) <= limit:
            return text
        cut = text[:limit]
        last_dot = max(cut.rfind(". "), cut.rfind(".\n"), cut.rfind("\n"))
        if last_dot >= limit // 2:
            return cut[:last_dot + 1].strip()
        return cut.rsplit(" ", 1)[0].strip()

    def infer_non_empty(prompt):
        # Returns None if stopped, returns "" if all retries still yield empty/non-alphanumeric text
        for attempt in range(MAX_EMPTY_RETRIES + 1):
            if check_state():
                return None
            res = infer_prompt(prompt, slot)
            if check_state():
                return None
            cleaned = lint_markdown(res)
            if cleaned and any(ch.isalnum() for ch in cleaned):
                return cleaned
            if attempt < MAX_EMPTY_RETRIES:
                if debug:
                    print(f"Empty response on attempt {attempt + 1}/{MAX_EMPTY_RETRIES + 1}, retrying...")
                time.sleep(0.25)
        return ""

    qualifier = extract_topic_qualifier(item)
    if context is None or context == "" or (qualifier and context.strip().lower() == qualifier.lower()):
        base_prompt = "Give a brief explanation of " + item + "."
    elif qualifier:
        base_prompt = "Give a brief explanation of " + item + " in the context of " + context + "."
    else:
        base_prompt = "Give a brief explanation of " + item + " (" + context + ")."

    explanation = infer_non_empty(base_prompt)
    if explanation is None:
        return False

    if improve_response.get() is True and explanation != "":
        critique = ""
        for attempt in range(MAX_EMPTY_RETRIES + 1):
            if check_state():
                return False
            exp_limit = 2600 if attempt == 0 else max(800, 2000 // attempt)
            exp_src = trim_to_boundary(explanation, exp_limit)
            raw_crit = infer_prompt(
                "Write a short critique with bullet points about the following text that is supposed to give"
                + " a brief overview of a topic mention any things that have missed in the text or things that"
                + " could be improved:\n" + exp_src,
                slot,
            )
            if check_state():
                return False
            cleaned_crit = lint_markdown(raw_crit)
            if cleaned_crit and any(ch.isalnum() for ch in cleaned_crit):
                critique = cleaned_crit
                break
            if attempt < MAX_EMPTY_RETRIES:
                time.sleep(0.25)

        if critique != "":
            best_revised = ""
            for attempt in range(MAX_EMPTY_RETRIES + 1):
                if check_state():
                    return False
                crit_limit = 800 if attempt == 0 else max(300, 700 // attempt)
                exp_rev_limit = 1800 if attempt == 0 else max(600, 1400 // attempt)
                crit_src = trim_to_boundary(critique, crit_limit)
                exp_src = trim_to_boundary(explanation, exp_rev_limit)
                raw_rev = infer_prompt(
                    "Use the following critique and given text to create a short, concise"
                    + " version of the given text. Only output the text without any notes or explanations."
                    + " Do not tell me that this is a revised version."
                    + " Do not start your response with \"In the context of the topic\"... .\n"
                    + "###CRITIQUE:\n" + crit_src + "\n###ORIGINAL TEXT:\n" + exp_src,
                    slot,
                )
                if check_state():
                    return False
                cleaned_rev = lint_markdown(raw_rev)
                cleaned_rev = re.sub(
                    r"^\s*#{1,6}\s*(?:revised\s*(?:text|version)?|concise\s*version|output)\s*:?\s*\n+",
                    "",
                    cleaned_rev,
                    flags=re.IGNORECASE,
                ).strip()
                cleaned_rev = lint_markdown(cleaned_rev)
                if is_complete_text(cleaned_rev):
                    best_revised = cleaned_rev
                    break
                if attempt < MAX_EMPTY_RETRIES:
                    if debug:
                        print(f"Incomplete/empty revision for {item!r} on attempt {attempt + 1}/{MAX_EMPTY_RETRIES + 1}, retrying...")
                    time.sleep(0.25)
            if best_revised != "":
                explanation = best_revised

    with state_lock:
        wiki[item] = explanation

    elapsed = time.time() - start_t
    update_averages("extract", elapsed)
    return True

def save_settings():
    stash_provider_values(inference_mode.get())
    # Persist all provider values except secrets (api keys)
    values_to_save = {m: {k: v for k, v in vals.items() if k != "key"}
                      for m, vals in provider_values.items()}
    state = {
        "provider": inference_mode.get(),
        "provider_values": values_to_save,
        "main_topic": entry_main_topic.get(),
        "num_layers": entry_num_layers.get(),
        "num_parallel": entry_num_parallel.get(),
        "improve_response": "1" if improve_response.get() else "0"
    }
    try:
        with open(settings_filename, 'w', encoding='utf-8') as f:
            json.dump(state, f)
        if debug: print("--Saved settings--")
    except Exception as e:
        if debug: print(f"Failed to save settings: {e}")


def load_settings():
    if not os.path.exists(settings_filename):
        return
    try:
        with open(settings_filename, 'r', encoding='utf-8') as f:
            state = json.load(f)
    except Exception as e:
        if debug: print(f"Failed to load settings: {e}")
        return

    saved_values = state.get("provider_values")
    for mode, vals in saved_values.items():
        if mode in provider_values and isinstance(vals, dict):
            provider_values[mode].update(vals)

    def set_entry(entry, key):
        value = state.get(key)
        if value is not None:
            entry.delete(0, tk.END)
            entry.insert(0, value)

    set_entry(entry_main_topic, "main_topic")
    set_entry(entry_num_layers, "num_layers")
    set_entry(entry_num_parallel, "num_parallel")

    if state.get("improve_response") == "1":
        improve_response.set(True)
    else:
        improve_response.set(False)

    # Restore the dropdown selection.
    provider = state.get("provider")
    if provider in PROVIDER_FIELDS:
        inference_mode.set(provider)
        provider_var.set({"oobabooga": "Oobabooga Old",
                          "oobabooga_new": "Oobabooga New",
                          "openai": "OpenAI",
                          "vllm": "vLLM",
                          "llamacpp": "llama.cpp"}[provider])
    update_provider_rows()

    if debug: print("--Loaded settings--")

def loop_over_topic(event=None):
    global is_paused, is_stopped, max_parallel
    is_paused = False
    is_stopped = False

    gui.after(0, lambda: button_go.grid_remove())
    gui.after(0, lambda: button_pause.grid())
    gui.after(0, lambda: button_stop.grid())
    gui.after(0, lambda: button_pause.config(text="Pause"))

    topic = entry_main_topic.get()
    layers_str = entry_num_layers.get()
    parallel_str = entry_num_parallel.get()
    no_topic = topic is None or topic.strip() == ""
    if not no_topic:
        topic = topic.strip()
    current_topic = topic

    if layers_str in [None, ""]:
        gui.after(0, lambda: label_info.config(text="The amount of layers cannot be empty!"))
        gui.after(0, reset_buttons)
        return
    try:
        layers = int(layers_str)
    except:
        gui.after(0, lambda: label_info.config(text="The amount of layers must be numeric!"))
        gui.after(0, reset_buttons)
        return
    if layers < 0 or layers > 8:
        gui.after(0, lambda: label_info.config(text="The amount of layers is limited to numbers 0-8!"))
        gui.after(0, reset_buttons)
        return

    if parallel_str in [None, ""]:
        gui.after(0, lambda: label_info.config(text="The number of parallel requests cannot be empty!"))
        gui.after(0, reset_buttons)
        return
    try:
        max_parallel = int(parallel_str)
    except:
        gui.after(0, lambda: label_info.config(text="The number of parallel requests must be numeric!"))
        gui.after(0, reset_buttons)
        return
    if max_parallel < 1 or max_parallel > 256:
        gui.after(0, lambda: label_info.config(text="The number of parallel requests is limited to numbers 1-256!"))
        gui.after(0, reset_buttons)
        return

    save_settings()

    gui.after(0, lambda: setup_progress_bars(layers))
    gui.after(0, lambda: setup_slots_grid(max_parallel))
    reset_stats()

    global avg_time_subtopic, avg_time_extract, branching_factor
    avg_time_subtopic = 2.0
    avg_time_extract = 10.0
    branching_factor = 5.0

    iterations = 0

    loaded_state = load_temp_data(topic, layers)
    if loaded_state:
        (
            loaded_topicwiki,
            loaded_wiki,
            loaded_subtopics,
            loaded_parents,
            loaded_node_layers,
            loaded_resolved_layers,
            loaded_resolved_edges,
        ) = loaded_state
        topicwiki.clear()
        for k, v in loaded_topicwiki.items():
            ck = clean_subtopic_name(k) or k.strip()
            topicwiki[ck] = "Subtopics: " + ", ".join(get_subtopic_list(v, ck))
        wiki.clear()
        for k, v in loaded_wiki.items():
            ck = clean_subtopic_name(k) or k.strip()
            wiki[ck] = lint_markdown(v)
        subtopic_parents.clear()
        for k, v in loaded_parents.items():
            ck = clean_subtopic_name(k) or k.strip()
            cv = clean_subtopic_name(v) or (v.strip() if isinstance(v, str) else v)
            subtopic_parents[ck] = cv
        subtopics = []
        for layer_list in loaded_subtopics:
            if layer_list is None:
                subtopics.append(None)
            else:
                cleaned_layer = []
                for item in layer_list:
                    ci = clean_subtopic_name(item)
                    if ci and ci not in cleaned_layer:
                        cleaned_layer.append(ci)
                subtopics.append(cleaned_layer)
        while len(subtopics) < layers + 1:
            subtopics.append(None)
        node_layers.clear()
        if isinstance(loaded_node_layers, dict) and loaded_node_layers:
            for k, v in loaded_node_layers.items():
                ck = clean_subtopic_name(k) or k.strip()
                if isinstance(v, int):
                    node_layers[ck] = v
        else:
            if not no_topic and current_topic:
                node_layers[current_topic] = 0
            for idx, layer_list in enumerate(subtopics):
                if layer_list:
                    lvl = idx if no_topic else idx + 1
                    for item in layer_list:
                        node_layers.setdefault(item, lvl)
        resolved_layers.clear()
        if isinstance(loaded_resolved_layers, list):
            for rl in loaded_resolved_layers:
                if isinstance(rl, int):
                    resolved_layers.add(rl)
        resolved_edges.clear()
        if isinstance(loaded_resolved_edges, dict):
            resolved_edges.update(loaded_resolved_edges)
        if debug: print("--Resumed from temp data--")
    else:
        topicwiki.clear()
        wiki.clear()
        subtopic_parents.clear()
        node_layers.clear()
        resolved_layers.clear()
        resolved_edges.clear()
        subtopics = [None] * (layers + 1)
        empty_file()
        if debug: print("--Emptied wiki file--")

    def rename_topic_node(old_name, new_name, drop_stale_wiki=True):
        """Rename an existing topic node across all wiki structures when a later
        conflict splits off. Returns True if an existing explanation was dropped
        so it can be regenerated with the qualified name."""
        if not old_name or not new_name or old_name == new_name:
            return False
        was_in_wiki = old_name in wiki
        if old_name in topicwiki:
            val = topicwiki.pop(old_name)
            topicwiki.setdefault(new_name, val)
        for pk in list(topicwiki.keys()):
            items = get_subtopic_list(topicwiki[pk], pk)
            replaced = []
            changed = False
            for it in items:
                target = new_name if it.lower() == old_name.lower() else it
                if target != it:
                    changed = True
                if target not in replaced and not is_self_subtopic(pk, target):
                    replaced.append(target)
            if changed:
                topicwiki[pk] = "Subtopics: " + ", ".join(replaced)
        if was_in_wiki:
            old_exp = wiki.pop(old_name)
            if not drop_stale_wiki:
                wiki.setdefault(new_name, old_exp)
        if old_name in subtopic_parents:
            par = subtopic_parents.pop(old_name)
            subtopic_parents.setdefault(new_name, par)
        for ck, pv in list(subtopic_parents.items()):
            if isinstance(pv, str) and pv.lower() == old_name.lower():
                subtopic_parents[ck] = new_name
        if old_name in node_layers:
            lvl = node_layers.pop(old_name)
            node_layers.setdefault(new_name, lvl)
        for l_idx, layer_list in enumerate(subtopics):
            if layer_list is not None:
                new_ll = []
                for x in layer_list:
                    nx = new_name if x.lower() == old_name.lower() else x
                    if nx not in new_ll:
                        new_ll.append(nx)
                subtopics[l_idx] = new_ll
        return was_in_wiki and drop_stale_wiki

    def bump_iterations():
        nonlocal iterations
        iterations += 1
        bump_iteration_count()
        gui.after(0, refresh_stats_label)

    def make_explain_task(item, context):
        def task(slot):
            if check_state(): return
            bump_iterations()
            if not generate_explanation(item, context, slot): return
            with state_lock:
                save_temp_data(topic, layers, topicwiki, wiki, subtopics)
        return task

    completed = False
    try:
        for layer in range(0, layers + 1):
            if check_state(): return

            if layers == 0:
                gui.after(0, lambda: label_current_task.config(text="Current task: Knowledge extraction"))

                if no_topic:
                    explain_list = list(default_root_topics)
                else:
                    explain_list = [current_topic]
                total_zero = len(explain_list)

                tasks = []
                for item in explain_list:
                    if item in wiki:
                        if debug:
                            print("Skipped extraction for " + item + " because it already exists.")
                        continue
                    context = "General knowledge" if no_topic else ""
                    tasks.append(make_explain_task(item, context))

                run_parallel_batch(tasks, 0, total_zero - len(tasks), total_zero, 0)
                if is_stopped: return

            elif layer == layers:
                gui.after(0, lambda: label_current_task.config(text="Current task: Knowledge extraction"))
                if subtopics[layer - 1] is not None:
                    layer_topics = subtopics[layer - 1]
                    total_in_layer = len(layer_topics)

                    tasks = []
                    queued_final = set()
                    for subtopic in layer_topics:
                        if subtopic is None:
                            continue
                        stripped = clean_subtopic_name(subtopic)
                        if stripped == "":
                            continue
                        if stripped in wiki or stripped in queued_final:
                            if debug:
                                print("Skipped subtopic " + stripped + " because it already exists.")
                            continue
                        queued_final.add(stripped)
                        context = resolve_context(stripped, topic, no_topic)
                        tasks.append(make_explain_task(stripped, context))

                    run_parallel_batch(tasks, layer, total_in_layer - len(tasks), total_in_layer, layers)
                    if is_stopped: return

            else:
                gui.after(0, lambda: label_current_task.config(text="Current task: Deriving subtopics"))
                if layer == 0:
                    # Seeding layer: single topic, stays serial on slot 0
                    gui.after(0, lambda: update_progress_ui(0, 0, 1))
                    gui.after(0, lambda: update_eta_ui(0, layers, 0, 1))

                    if subtopics[layer] is None:
                        subtopics[layer] = []

                    if no_topic:
                        if len(subtopics[layer]) == 0:
                            for subtopic in default_root_topics:
                                subtopics[layer].append(subtopic)
                                node_layers.setdefault(subtopic, 0)
                                if subtopic not in subtopic_parents:
                                    subtopic_parents[subtopic] = "General knowledge"
                    else:
                        node_layers.setdefault(current_topic, 0)
                        if current_topic not in topicwiki:
                            bump_iterations()
                            new_subs = generate_subtopics(current_topic, "", 0)
                            if new_subs is None: return
                            with state_lock:
                                for cleaned in new_subs:
                                    if cleaned and cleaned not in subtopics[layer]:
                                        subtopics[layer].append(cleaned)
                                        node_layers.setdefault(cleaned, 1)
                                save_temp_data(topic, layers, topicwiki, wiki, subtopics)
                        elif debug:
                            print("Skipped subtopic exploration for " + current_topic + " because it is already done.")

                        if current_topic not in wiki:
                            bump_iterations()
                            if not generate_explanation(current_topic, "", 0): return
                            with state_lock:
                                save_temp_data(topic, layers, topicwiki, wiki, subtopics)
                        elif debug:
                            print("Skipped extraction for " + current_topic + " because it already exists.")

                    gui.after(0, lambda: update_progress_ui(0, 1, 1))
                    continue

                if subtopics[layer - 1] is None:
                    continue

                layer_topics = subtopics[layer - 1]
                num_topics = len(layer_topics)
                total_tasks = num_topics * 2

                if subtopics[layer] is None:
                    subtopics[layer] = []

                # --- Phase A: parallel subtopic derivation ---
                derive_tasks = []
                queued_derive = set()
                skipped = 0
                for t in layer_topics:
                    cleaned_t = clean_subtopic_name(t) if t is not None else ""
                    if cleaned_t == "":
                        skipped += 1
                        continue
                    if cleaned_t in topicwiki or cleaned_t in queued_derive:
                        skipped += 1
                        if debug:
                            print("Skipped subtopic exploration for " + cleaned_t + " because it is already done.")
                        continue
                    queued_derive.add(cleaned_t)

                    def make_derive_task(item=cleaned_t):
                        def task(slot):
                            if check_state(): return
                            bump_iterations()
                            context = resolve_context(item, topic, no_topic)
                            new_subs = generate_subtopics(item, context, slot, record_parents=False)
                            if new_subs is None: return
                            with state_lock:
                                save_temp_data(topic, layers, topicwiki, wiki, subtopics)
                        return task
                    derive_tasks.append(make_derive_task())

                run_parallel_batch(derive_tasks, layer, skipped, total_tasks, layers)
                if is_stopped: return

                # --- Phase A2: parallel conflict resolution for derived subtopics ---
                regen_explain_items = []
                conflict_tasks_count = 0
                if layer not in resolved_layers:
                    child_layer = layer if no_topic else layer + 1
                    existing_by_key = {}
                    prior_node_names_ci = set()

                    if not no_topic and current_topic:
                        rk = normalize_conflict_key(current_topic)
                        if rk:
                            existing_by_key.setdefault(rk, []).append({
                                "name": current_topic,
                                "parent": "",
                                "layer": 0,
                                "qualified": has_topic_qualifier(current_topic),
                            })
                        prior_node_names_ci.add(current_topic.lower())

                    for prev_idx in range(0, layer):
                        prev_list = subtopics[prev_idx]
                        if not prev_list:
                            continue
                        fallback_lvl = prev_idx if no_topic else prev_idx + 1
                        for existing_name in prev_list:
                            ek = normalize_conflict_key(existing_name)
                            if ek:
                                existing_by_key.setdefault(ek, []).append({
                                    "name": existing_name,
                                    "parent": subtopic_parents.get(existing_name, ""),
                                    "layer": node_layers.get(existing_name, fallback_lvl),
                                    "qualified": has_topic_qualifier(existing_name),
                                })
                            prior_node_names_ci.add(existing_name.lower())

                    proposed_by_key = {}
                    parent_raw_children = []
                    seen_parents_a2 = set()
                    for t in layer_topics:
                        p_name = clean_subtopic_name(t) if t is not None else ""
                        if not p_name or p_name in seen_parents_a2 or p_name not in topicwiki:
                            continue
                        seen_parents_a2.add(p_name)
                        raw_children = get_subtopic_list(topicwiki[p_name], p_name)
                        parent_raw_children.append((p_name, raw_children))
                        for rc in raw_children:
                            ck = normalize_conflict_key(rc)
                            if ck:
                                proposed_by_key.setdefault(ck, []).append((p_name, rc))

                    edge_resolutions = {}
                    conflict_tasks = []
                    cached_conflict_groups = 0

                    for ck, occurrences in proposed_by_key.items():
                        prior_cands = existing_by_key.get(ck, [])
                        if not prior_cands and len(occurrences) == 1:
                            p_only, rc_only = occurrences[0]
                            edge_resolutions[f"{p_only}\t{rc_only}"] = rc_only
                            continue

                        if ck in resolved_edges:
                            cached_conflict_groups += 1
                            continue

                        def make_conflict_task(group_key=ck, seed_cands=prior_cands, group_occ=occurrences):
                            def task(slot):
                                if check_state():
                                    return
                                cands = [dict(c) for c in seed_cands]
                                group_map = {}
                                renames = []
                                start_idx = 0
                                if not cands:
                                    p0, r0 = group_occ[0]
                                    cands.append({
                                        "name": r0,
                                        "parent": p0,
                                        "layer": child_layer,
                                        "qualified": has_topic_qualifier(r0),
                                        "is_local_seed": True,
                                    })
                                    group_map[f"{p0}\t{r0}"] = r0
                                    start_idx = 1

                                for p_cur, r_cur in group_occ[start_idx:]:
                                    if check_state():
                                        return
                                    bump_iterations()
                                    decision = resolve_single_conflict(
                                        r_cur, p_cur, cands, child_layer, topic, no_topic, slot
                                    )
                                    if decision is None:
                                        return
                                    kind, chosen_name = decision
                                    if kind == "link":
                                        group_map[f"{p_cur}\t{r_cur}"] = chosen_name
                                    else:
                                        if not cands[0].get("qualified") and not has_topic_qualifier(cands[0]["name"]):
                                            p_first = cands[0].get("parent", "")
                                            can_qualify = bool(
                                                p_first
                                                and p_first != "General knowledge"
                                                and cands[0].get("layer", 0) >= 1
                                                and (no_topic or p_first.lower() != topic.lower())
                                            )
                                            if can_qualify:
                                                old_first = cands[0]["name"]
                                                qual_first = f"{base_topic_name(old_first)} ({format_parent_qualifier(p_first)})"
                                                cands[0]["name"] = qual_first
                                                cands[0]["qualified"] = True
                                                for gk, gv in list(group_map.items()):
                                                    if gv == old_first:
                                                        group_map[gk] = qual_first
                                                if not cands[0].get("is_local_seed"):
                                                    renames.append([old_first, qual_first])

                                        existing_match = next(
                                            (c["name"] for c in cands if c["name"].lower() == chosen_name.lower()),
                                            None,
                                        )
                                        if existing_match is not None:
                                            group_map[f"{p_cur}\t{r_cur}"] = existing_match
                                        else:
                                            cands.append({
                                                "name": chosen_name,
                                                "parent": p_cur,
                                                "layer": child_layer,
                                                "qualified": True,
                                            })
                                            group_map[f"{p_cur}\t{r_cur}"] = chosen_name

                                with state_lock:
                                    resolved_edges[group_key] = {
                                        "mapping": group_map,
                                        "renames": renames,
                                    }
                                    save_temp_data(topic, layers, topicwiki, wiki, subtopics)
                            return task

                        conflict_tasks.append(make_conflict_task())

                    conflict_tasks_count = cached_conflict_groups + len(conflict_tasks)
                    if conflict_tasks:
                        gui.after(0, lambda: label_current_task.config(text="Current task: Resolving conflicts"))
                        total_with_conflicts = total_tasks + conflict_tasks_count
                        conflict_start = skipped + len(derive_tasks) + cached_conflict_groups
                        run_parallel_batch(conflict_tasks, layer, conflict_start, total_with_conflicts, layers)
                        if is_stopped:
                            return

                    with state_lock:
                        all_renames = []
                        for ck_res, res_data in resolved_edges.items():
                            for ek, ev in res_data.get("mapping", {}).items():
                                edge_resolutions[ek] = ev
                            for rn in res_data.get("renames", []):
                                if len(rn) == 2 and rn not in all_renames:
                                    all_renames.append(rn)

                        rename_lookup = {}
                        for old_nm, new_nm in all_renames:
                            rename_lookup[old_nm] = new_nm
                            prior_node_names_ci.discard(old_nm.lower())
                            prior_node_names_ci.add(new_nm.lower())
                            if rename_topic_node(old_nm, new_nm, drop_stale_wiki=True):
                                if new_nm not in regen_explain_items:
                                    regen_explain_items.append(new_nm)

                        new_layer_list = []
                        for orig_parent, raw_children in parent_raw_children:
                            actual_parent = rename_lookup.get(orig_parent, orig_parent)
                            resolved_children = []
                            for rc in raw_children:
                                res_child = edge_resolutions.get(f"{orig_parent}\t{rc}", rc)
                                res_child = rename_lookup.get(res_child, res_child)
                                if is_self_subtopic(actual_parent, res_child):
                                    continue
                                if res_child not in resolved_children:
                                    resolved_children.append(res_child)
                                if res_child not in subtopic_parents:
                                    subtopic_parents[res_child] = actual_parent
                                node_layers.setdefault(res_child, child_layer)
                                if (
                                    res_child.lower() not in prior_node_names_ci
                                    and res_child not in new_layer_list
                                ):
                                    new_layer_list.append(res_child)
                            topicwiki[actual_parent] = "Subtopics: " + ", ".join(resolved_children)

                        subtopics[layer] = new_layer_list
                        resolved_layers.add(layer)
                        resolved_edges.clear()
                        save_temp_data(topic, layers, topicwiki, wiki, subtopics)

                # --- Phase B: parallel explanations (only after ALL derivations & conflict resolutions finished) ---
                gui.after(0, lambda: label_current_task.config(text="Current task: Knowledge extraction"))
                layer_topics = subtopics[layer - 1]
                earlier_missing = []
                for prev_idx in range(0, layer - 1):
                    for prev_item in (subtopics[prev_idx] or []):
                        if prev_item not in wiki and prev_item not in earlier_missing:
                            earlier_missing.append(prev_item)
                for rx in regen_explain_items:
                    if rx not in earlier_missing:
                        earlier_missing.append(rx)
                explain_candidates = list(layer_topics) + [x for x in earlier_missing if x not in layer_topics]
                total_tasks = skipped + len(derive_tasks) + conflict_tasks_count + len(explain_candidates)

                explain_tasks = []
                queued_explain_b = set()
                skipped_b = 0
                for t in explain_candidates:
                    cleaned_t = clean_subtopic_name(t) if t is not None else ""
                    if cleaned_t == "":
                        skipped_b += 1
                        continue
                    if cleaned_t in wiki or cleaned_t in queued_explain_b:
                        skipped_b += 1
                        if debug:
                            print("Skipped extraction for " + cleaned_t + " because it already exists.")
                        continue
                    queued_explain_b.add(cleaned_t)
                    context = resolve_context(cleaned_t, topic, no_topic)
                    explain_tasks.append(make_explain_task(cleaned_t, context))

                phase_b_start = skipped + len(derive_tasks) + conflict_tasks_count + skipped_b
                run_parallel_batch(explain_tasks, layer, phase_b_start, total_tasks, layers)
                if is_stopped: return

            print_to_file((topicwiki, wiki))
            if debug: print("--Saved current wiki--")

        completed = True

    finally:
        stop_stats()
        gui.after(0, reset_buttons)
        if is_stopped:
            gui.after(0, lambda: label_current_task.config(text="Current task: Stopped by user"))
            gui.after(0, lambda: label_eta.config(text="Estimated time remaining: N/A"))
        elif completed:
            gui.after(0, lambda: label_eta.config(text="Finished!"))
            gui.after(0, lambda: label_current_task.config(text="Current task: Done"))
            try:
                generate_html_wiki(topic, layers)
            except Exception as e:
                print("HTML generation failed:", e)
                gui.after(0, lambda e=e: label_info.config(text="HTML generation failed: " + str(e)))
            if os.path.exists(temp_filename):
                try:
                    os.remove(temp_filename)
                    if debug: print("--Deleted temp data file--")
                except Exception as e:
                    if debug: print(f"Failed to delete temp data: {e}")
        else:
            gui.after(0, lambda: label_current_task.config(text="Current task: Error occurred"))
            gui.after(0, lambda: label_eta.config(text="Estimated time remaining: N/A"))

    return (topicwiki, wiki)

def open_output():
    os.system(r'start ' + os.path.dirname(os.path.abspath(inspect.getframeinfo(inspect.currentframe()).filename)))

def start_loop_thread(event=None):
    if str(button_go['state']) == tk.NORMAL:
        threading.Thread(target=loop_over_topic, daemon=True).start()

def on_provider_change(event=None):
    stash_provider_values(inference_mode.get())  # keep edits for the old provider
    provider = provider_var.get()
    if provider == "Oobabooga Old":
        inference_mode.set("oobabooga")
    elif provider == "Oobabooga New":
        inference_mode.set("oobabooga_new")
    elif provider == "OpenAI":
        inference_mode.set("openai")
    elif provider == "llama.cpp":
        inference_mode.set("llamacpp")
    else:
        inference_mode.set("vllm")
    update_provider_rows()


def update_provider_rows():
    apply_provider_values(inference_mode.get())


gui = tk.Tk()
gui.geometry("700x500")
gui.minsize(600, 450)
gui.title("AutoWikiGen")

gui.columnconfigure(2, weight=2)
gui.columnconfigure(3, weight=1)

tk.Label(gui, text="AutoWikiGen", font=15).grid(row=0, column=2, columnspan=2, padx=(0, 72))

inference_mode = tk.StringVar(value="oobabooga_new")
provider_var = tk.StringVar(value="Oobabooga New")

tk.Label(gui, text="Model provider:").grid(row=1, column=1, sticky="w", padx=(0, 10))
provider_box = ttk.Combobox(gui, textvariable=provider_var, state="readonly",
                            values=["Oobabooga Old", "Oobabooga New", "OpenAI", "vLLM", "llama.cpp"])
provider_box.grid(row=1, column=2, columnspan=3, sticky="ew")
provider_box.bind("<<ComboboxSelected>>", on_provider_change)

label_field1 = tk.Label(gui, text="")
label_field1.grid(row=2, column=1, sticky="w", padx=(0, 10))
entry_field1 = tk.Entry(gui)
entry_field1.grid(row=2, column=2, columnspan=3, sticky="ew")

label_field2 = tk.Label(gui, text="")
label_field2.grid(row=3, column=1, sticky="w", padx=(0, 10))
entry_field2 = tk.Entry(gui)
entry_field2.grid(row=3, column=2, columnspan=3, sticky="ew")

tk.Label(gui, text="Main Topic (optional):").grid(row=4, column=1, sticky="w", padx=(0, 10))
entry_main_topic = tk.Entry(gui)
entry_main_topic.grid(row=4, column=2, columnspan=3, sticky="ew")
tk.Label(gui, text="Num of Layers (e.g. 2):").grid(row=5, column=1, sticky="w", padx=(0, 10))
entry_num_layers = tk.Entry(gui)
entry_num_layers.grid(row=5, column=2, columnspan=3, sticky="ew")
tk.Label(gui, text="Num of parallel requests:").grid(row=6, column=1, sticky="w", padx=(0, 10))
entry_num_parallel = tk.Entry(gui)
entry_num_parallel.insert(0, "1")
entry_num_parallel.grid(row=6, column=2, columnspan=3, sticky="ew")

improve_response = tk.BooleanVar()
check_improve_response = tk.Checkbutton(gui, text="Improve Response (uses more tokens)", variable=improve_response)
check_improve_response.grid(row=10, column=2, sticky="ew", pady=(0, 10))
button_go = tk.Button(gui, text="GO", command=start_loop_thread, bg="#ddd")
button_go.grid(row=11, column=2, columnspan=2, sticky="ew", pady=(0, 10))

button_pause = tk.Button(gui, text="Pause", command=toggle_pause, bg="#ddd")
button_pause.grid(row=11, column=2, sticky="ew", padx=(0, 5), pady=(0, 10))
button_pause.grid_remove() # Hidden by default

button_stop = tk.Button(gui, text="STOP", command=stop_generation, bg="#f99")
button_stop.grid(row=11, column=3, sticky="ew", padx=(5, 0), pady=(0, 10))
button_stop.grid_remove() # Hidden by default

task_status_frame = tk.Frame(gui)
task_status_frame.grid(row=12, column=0, columnspan=6, sticky="ew", pady=(0, 5), padx=5)

label_current_task = tk.Label(task_status_frame, text="Current task: Waiting...", font=("Arial", 10, "bold"))
label_current_task.pack(side="left")

label_eta = tk.Label(task_status_frame, text="Estimated time remaining: N/A", font=("Arial", 10))
label_eta.pack(side="right")

progress_frame = tk.Frame(gui)
progress_frame.grid(row=13, column=0, columnspan=6, sticky="ew", padx=5, pady=(0, 10))

slots_frame = tk.Frame(gui)
slots_frame.grid(row=14, column=0, columnspan=6, sticky="nsew")
gui.rowconfigure(14, weight=1) # Slot grid expands dynamically

tk.Label(gui, text="Lennert Müller\nFaray Technologies").grid(row=15, column=0, columnspan=2, sticky="sw", pady=(0, 2), padx=5)

label_info = tk.Label(gui, text="")
label_info.grid(row=15, column=2, sticky="ew")

button_open_result = tk.Button(gui, text="Output Folder", command=open_output, bg="#ddd")
button_open_result.grid(row=15, column=5, sticky="ew", padx=5)

# Initial single-slot grid + background refresher for colors/timers
setup_slots_grid(1)
threading.Thread(target=slot_updater_loop, daemon=True).start()

# Load saved settings, then show the matching provider rows
load_settings()
update_provider_rows()

gui.bind("<Return>", start_loop_thread)

gui.tkraise()
gui.mainloop()