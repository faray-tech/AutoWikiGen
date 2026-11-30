# AutoWikiGen

**Simple recursive knowledge extractor for LLMs**

[![License](https://img.shields.io/badge/License-BSD%203--Clause-blue.svg)](LICENSE)

AutoWikiGen recursively prompts a language model to break a root topic down into layers of subtopics and create explanations for each of them, compiling the resulting knowledge graph into a browsable, offline HTML wiki and a raw text dump.

![Screenshot of AutoWikiGen during knowledge extraction](screenshot.png)

## Concept & Motivation

### LLMs as Lossy Text Compression

AutoWikiGen is designed to demonstrate how Large Language Models can be treated as a form of lossy compression for their input training text. By starting from a single topic and recursively unpacking subtopics and explanations without external retrieval or web search, AutoWikiGen reconstructs a structured encyclopedia purely from the model's weights—showing how well world knowledge is compressed inside the model.

Note that this is fundamentally different from knowledge distillation, where outputs from a large, capable teacher LLM are used to train a smaller LLM. No model training takes place here. The model's compressed internal knowledge is unpacked directly into human-readable articles.

### High-Concurrency Throughput & Continuous Batching

AutoWikiGen also showcases how dramatically LLM token generation throughput scales under high request concurrency. When the backend server uses continuous batching, dozens of subtopic and article prompts can be evaluated in parallel across shared weight reads instead of one by one. Such high request concurrency is normally not feasible on consumer graphics cards due to KV-cache VRAM limits, but works well here because each isolated request only needs a small context window of 1024 or 2048 tokens.

For example, on a 2x RTX 2080 Ti NVLink setup, which is roughly comparable to a single RTX 4090, we achieved the following speeds running Mistral-Nemo-Instruct-2407-Q4_K_M:
- **Concurrency 1**: ~60 tok/s
- **Concurrency 48**: ~350 tok/s

Most of this speedup comes from continuous batching keeping the GPUs compute-bound rather than memory-bandwidth-bound. The GUI visualizes each active worker slot in real time and tracks overall iteration count and tokens per second.

## Requirements

- **Python**: Python 3.8+ with tkinter
- **Python Packages**:
  - requests — required for LLM backends
  - markdown-it-py or markdown — used to render Markdown explanations into clean HTML
  - openai *(optional)* — only required when using the OpenAI provider
- **Inference Backend** (choose one):
  - **[llama.cpp](https://github.com/ggml-org/llama.cpp)** — recommended for local GGUF inference with continuous batching
  - **[vLLM](https://github.com/vllm-project/vllm)** — high-throughput OpenAI-compatible server
  - **[text-generation-webui (Oobabooga)](https://github.com/oobabooga/text-generation-webui)** — OpenAI-compatible (New) or legacy (Old) API
  - **OpenAI API**

Install the Python dependencies with:

```bash
pip install requests markdown-it-py
```

## Recommended Models

Older instruct models from ~2024, especially Mistral/Ministral instruct releases are favorable for AutoWikiGen because they naturally produce shorter, more to-the-point responses and still behave well even when you do not strictly adhere to their canonical chat prompt template.

**Avoid these model families**: Llama 2, DeepSeek, Qwen.

### Tested GGUF Models

The following quantized GGUF models match the presets in [commands.txt](commands.txt):

| Model File | Quantization | Links |
| :--- | :--- | :--- |
| Mistral-Nemo-Instruct-2407-Q4_K_M.gguf | Q4_K_M (~7.5 GB) | [Direct Download](https://huggingface.co/bartowski/Mistral-Nemo-Instruct-2407-GGUF/resolve/main/Mistral-Nemo-Instruct-2407-Q4_K_M.gguf) · [HF Repo](https://huggingface.co/bartowski/Mistral-Nemo-Instruct-2407-GGUF) |
| Ministral-3-8B-Instruct-2512-Q5_K_M.gguf | Q5_K_M (~6.1 GB) | [Direct Download](https://huggingface.co/mistralai/Ministral-3-8B-Instruct-2512-GGUF/resolve/main/Ministral-3-8B-Instruct-2512-Q5_K_M.gguf) · [HF Repo](https://huggingface.co/mistralai/Ministral-3-8B-Instruct-2512-GGUF) |
| Ministral-3-3B-Instruct-2512-Q5_K_M.gguf | Q5_K_M (~2.5 GB) | [Direct Download](https://huggingface.co/mistralai/Ministral-3-3B-Instruct-2512-GGUF/resolve/main/Ministral-3-3B-Instruct-2512-Q5_K_M.gguf) · [HF Repo](https://huggingface.co/mistralai/Ministral-3-3B-Instruct-2512-GGUF) |

## Usage

### 1. Start the Inference Server

Example `llama-server` commands. Add `-ts 47,53` on dual-GPU systems and scale `-c` and `--parallel` to fit your VRAM:

**Recommended presets for Mistral-Nemo-Instruct-2407-Q4_K_M with 22GB+ VRAM:**

```bash
# Normal generation (48 parallel slots)
llama-server.exe -m Mistral-Nemo-Instruct-2407-Q4_K_M.gguf -c 49152 -ngl 99 --parallel 48

# With "Improve Response" enabled (24 parallel slots, longer prompts per slot)
llama-server.exe -m Mistral-Nemo-Instruct-2407-Q4_K_M.gguf -c 49152 -ngl 99 --parallel 24
```

**Max concurrency presets (22GB+ VRAM):**

```bash
llama-server.exe -m Mistral-Nemo-Instruct-2407-Q4_K_M.gguf -c 49152 -ngl 99 --parallel 96
llama-server.exe -m Ministral-3-8B-Instruct-2512-Q5_K_M.gguf -c 73728 -ngl 80 --parallel 72
llama-server.exe -m Ministral-3-3B-Instruct-2512-Q5_K_M.gguf -c 98304 -ngl 99 --parallel 96
```

### 2. Run AutoWikiGen

Launch the GUI:

```bash
python autowikigen.py
```

1. **Select a Model Provider** (e.g., llama.cpp with default URL 127.0.0.1:9931).
2. **Enter a Main Topic** e.g., cinematography or personal computing, or leave it empty to generate a general-knowledge wiki starting from 10 root topics (*Linguistics, Mathematics, Physics, Chemistry, Philosophy, Biology, History, Computer Science, Economics, Psychology*).
3. **Set Num of Layers** (0–8, e.g., 2 or 3). Each layer expands every discovered topic into new subtopics; the final layer extracts explanations inline as sections.
4. **Set Num of Parallel Requests** (1–256) to match the --parallel slot count of your server.
5. **(Optional) Enable Improve Response** to run an extra critique-and-revision pass on every article. This uses roughly 4x the amount of tokens per explanation.
6. **Click GO** (or press Enter).
   - You can pause & resume or stop at any time. Progress is checkpointed after every task to wikitempdata.txt and automatically resumes if restarted with the same topic and layer count.
   - Once finished, click the Output Folder button or open wiki/index.html in your browser.

Pre-generated sample wikis are available in [examples/cinematography/](examples/cinematography/index.html) and [examples/personal computing/](examples/personal%20computing/index.html).

---

### Configuration

GUI settings are automatically saved to wikisettings.txt whenever a run starts.

| Setting | Range / Default | Description |
| :--- | :--- | :--- |
| `Model provider` | `Oobabooga New` | Backend API mode: Oobabooga Old, Oobabooga New, OpenAI, vLLM, or llama.cpp. |
| `URL / Model` | Provider-specific | Default endpoints: 127.0.0.1:9931 (llama.cpp), 127.0.0.1:8000 (vLLM), 127.0.0.1:5000 (Oobabooga). |
| `Main Topic` | Empty *(optional)* | Root subject of the wiki. When left blank, seeds generation with 10 default academic root topics. |
| `Num of Layers` | `0`–`8` | Depth of recursive subtopic expansion (0 explains only the root topic, 3–4 produces hundreds of pages). |
| `Num of parallel requests` | `1`–`256` | Maximum concurrent worker slots dispatched in each continuous-batching phase. |
| `Improve Response` | `Disabled` | Runs a bullet-point self-critique followed by a concise rewrite for each generated explanation. |

## Troubleshooting

### llama.cpp logs a warning about 2 BOS tokens
When using llama-server, you will see warnings in the server console such as:
```
llm_tokenizer_bpe_session::check_double_bos_eos: Added a BOS token to the prompt as specified by the model but the prompt also starts with a BOS token. So now the final prompt starts with 2 BOS tokens. Are you sure this is what you want?
```
This warning can be safely ignored. AutoWikiGen explicitly prefixes completion prompts with `<s>`. From practical testing with Mistral-Nemo-Instruct-2407-Q4_K_M, output quality and adherence are trivially better with the second begin-of-string token present.

### Out-of-memory (OOM) errors or slow generation at high concurrency
In llama.cpp, total context -c is divided across all --parallel slots (e.g., -c 49152 --parallel 48 allocates 1024 tokens of KV cache per slot).
If you run out of VRAM, lower -c and --parallel proportionally, reduce -ngl, or switch to a smaller model/quantization. Also avoid setting *Num of parallel requests* in AutoWikiGen higher than your server's --parallel flag, as excess requests will simply queue up and may time out.

### Generation resumed from old data instead of starting fresh
AutoWikiGen saves intermediate state to wikitempdata.txt and automatically resumes if the Main Topic and Num of Layers match the interrupted run. Delete wikitempdata.txt before clicking GO if you want to regenerate the same topic and layer count from scratch.

## Project Structure

```
AutoWikiGen/
├── autowikigen.py      # Tkinter GUI, parallel batch scheduler, LLM client & HTML wiki builder
├── commands.txt        # Reference llama-server launch commands & concurrency presets
├── examples/           # Pre-generated example HTML wikis
├── LICENSE             # 3-Clause BSD License
└── README.md           # Project documentation
```

## Disclaimer

AutoWikiGen was developed in assistance with LLMs.
Used models: Kimi K3, Gemini 4 Carbon, Gemini 3.1 Pro, Mistral Large 2, Claude Opus 3, GPT-4-Turbo

## License

Licensed under the 3-Clause BSD License. See [LICENSE](LICENSE) for details.
