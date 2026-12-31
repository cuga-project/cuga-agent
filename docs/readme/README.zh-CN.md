<!-- l10n-source: README.md · written: 2026-12-31 · method: AI-assisted summary, reviewed for technical accuracy -->

# CUGA

> 本文是[英文 README](../../README.md) 的中文简介，由 AI 辅助编写，内容以英文版为准。如发现表述不准确或不通顺之处，欢迎在 [Issues](https://github.com/cuga-project/cuga-agent/issues) 中反馈。
>
> This page is an AI-assisted Chinese summary of the [English README](../../README.md); the English version is authoritative. Corrections are welcome.

**企业级智能体运行框架（agent harness）：在自主可控的环境中，实现受策略约束的自动化。**

CUGA 可根据业务请求，在应用、API 和文档之间执行操作。你可以将它部署在私有云或离线环境中，通过细粒度的执行策略（policy）约束其行为，并在自有基础设施上使用开源模型。你还可以接入自己的工具、配置工作流，并针对不同工作负载优化推理配置。

**[快速开始](#快速开始)** · **[使用 AI 编程助手](#使用-ai-编程助手)** · **[在中国大陆使用](#在中国大陆使用)** · **[文档（英文）](https://docs.cuga.dev)** · **[Discord](https://discord.gg/PN3Zdq4dEd)**

[Apache 2.0](../../LICENSE) · Configurable Generalist Agent（可配置通用智能体）

---

## CUGA 能做什么

| 你的关注点 | CUGA 提供的能力 |
| --- | --- |
| **自主可控** | 在你自己的环境中运行；接入私有部署的模型和工具；可为离线环境预先下载所需的辅助模型（如嵌入模型）；用于推理的大模型需自行部署推理服务。 |
| **执行策略** | 阻止不符合策略的意图（Intent Guard），调用指定工具前须经人工审批（Tool Approval），用 Playbook（标准操作流程）引导工作流，并配置工具级防护（ToolGuard）。 |
| **推理效率** | 选用开源模型，调整思考模式（reasoning mode），自动筛选相关工具，设置工具调用次数上限，并可启用 Run Receipt 查看每次运行的 token 用量。 |
| **快速交付** | 接入 MCP 服务器、OpenAPI 服务和 Python 工具；在管理界面中配置并测试智能体，确认无误后再发布版本。 |
| **定时与事件驱动自动化** | 通过单独部署的事件服务（events service），按定时计划、Webhook 或应用事件触发智能体运行，并在 Events Studio 中查看运行历史。 |
| **技能与经验复用** | 加载任务专用技能（Skills），并通过配置好的 Evolve 集成检索相关指导和用户偏好。 |
| **多智能体** | CugaSupervisor 可以将任务分派给本地 CUGA 智能体以及支持 A2A 的远程智能体。CUGA 也可以作为 MCP 服务器提供能力，或通过 A2A 被其他智能体调用；此外，还可以通过 ACP（Agent Client Protocol）与 Zed 等编辑器集成。 |

## 快速开始

在中国大陆？请先按[在中国大陆使用](#在中国大陆使用)设置镜像环境变量，再在同一终端中执行以下步骤。

如果你使用 Claude Code、Cursor、Codex 或 Bob，也可以[让 AI 编程助手完成安装和配置](#使用-ai-编程助手)。手动安装请按以下步骤操作。

从 [PyPI](https://pypi.org/project/cuga/) 安装 CUGA，无需克隆本仓库。需要 Python 3.11.5 至 3.14（推荐 3.12）和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。

```bash
uv init my-cuga-app --python 3.12
cd my-cuga-app
uv add cuga
echo ".env" >> .gitignore   # 避免将 API Key 提交到 git
```

在项目目录中创建 `.env` 文件，设置模型提供商、模型名称和 API Key。以 OpenAI 为例：

```dotenv
AGENT_SETTING_CONFIG=settings.openai.toml
OPENAI_API_KEY=your-api-key
MODEL_NAME=your-model-name
```

使用千问（Qwen）等国内模型服务，请参见[在中国大陆使用](#在中国大陆使用)第 3 步；其他提供商参见英文文档：[模型配置](configuration-guide.md#supported-platforms)。然后启动：

```bash
uv run cuga start manager --crm
```

在浏览器中打开终端中显示的本地地址，进入 `/manage` 页面，即可试用 CRM 工具、配置策略，并在发布前测试草稿配置。

也可以作为 Python 库使用。请先按上文配置模型，然后将以下代码保存为项目目录中的 `main.py`，并运行 `uv run python main.py`：

```python
import asyncio
from cuga import CugaAgent
from langchain_core.tools import tool

@tool
def get_weather(city: str) -> str:
    """返回指定城市的天气（示例数据）。"""
    return f"{city}：晴，24°C"

agent = CugaAgent(tools=[get_weather])

async def main():
    result = await agent.invoke("北京现在天气怎么样？")
    print(result.answer)

asyncio.run(main())
```

如需修改 CUGA 本身的代码，请参见[从源码开发](#从源码开发)。

## 使用 AI 编程助手

在项目目录中打开 Claude Code、Cursor、Codex 或 IBM Bob，粘贴以下提示词：

```text
Run `uv tool install --upgrade cuga-harness-kit`, then `cuga-harness-kit init` in this folder. Read and follow the full `using-cuga` skill.
```

[cuga-harness-kit](https://github.com/cuga-project/cuga-harness-kit) 会在项目中添加技能（Skills），指导 AI 编程助手使用 CUGA 进行开发。随后，助手会：

1. 配置模型提供商，检查模型能否正常响应，并在项目需要时安装 CUGA。
2. 询问你想构建什么，并帮助你选择使用 Python SDK 还是 CUGA 服务器。
3. 帮助你添加工具、策略、知识库和多智能体协作。

AI 智能体也可以直接阅读 Markdown 格式的英文文档，入口为 [docs.cuga.dev/llms.txt](https://docs.cuga.dev/llms.txt)。

## 在中国大陆使用

CUGA 无需依赖 OpenAI 官方托管服务，可接入兼容 OpenAI API 的模型服务，例如阿里云百炼（千问 Qwen）。

**1. 使用国内 PyPI 镜像加速安装**（以[清华大学 TUNA 镜像](https://mirrors.tuna.tsinghua.edu.cn/help/pypi/)为例）：

```bash
# uv：通过环境变量指定默认索引
export UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple
```

如果本机没有 Python 3.12，uv 会从 GitHub 下载，可能较慢；可先自行安装 Python 3.12，或用 `UV_PYTHON_INSTALL_MIRROR` 指定镜像。在 Linux 上，安装 torch 时会一并下载 CUDA 相关的包，体积较大。

如果使用 pip 而不是 uv：

```bash
pip install cuga -i https://pypi.tuna.tsinghua.edu.cn/simple
```

**2. 配置 Hugging Face 镜像**：默认配置下，策略和知识库功能会从 Hugging Face 下载嵌入模型，并在本地运行。如果无法直接访问 Hugging Face，可以配置镜像地址：

```bash
export HF_ENDPOINT=https://hf-mirror.com
```

设置好以上环境变量后，回到[快速开始](#快速开始)，在同一终端中继续。

（可选）完成快速开始中的 `uv add cuga` 后，可以在项目目录中预先下载所需模型（同样需要设置 `HF_ENDPOINT`）：

```bash
export FASTEMBED_CACHE_PATH="$HOME/.cache/cuga/fastembed"
uv run python -m scripts.preload_models
```

设置 `FASTEMBED_CACHE_PATH` 是为了让脚本把模型存入 CUGA 读取的缓存目录；不设置时，模型会下载到临时目录，CUGA 首次使用时还会重新下载。下载失败的模型会被跳过而不报错，请确认输出中没有 fastembed 相关的 `preload skipped` 提示。

**3. 使用千问（Qwen）**：在阿里云百炼控制台获取 API Key（参见 [OpenAI 兼容说明](https://help.aliyun.com/zh/model-studio/compatibility-of-openai-with-dashscope)），然后在项目目录的 `.env` 文件中写入：

```dotenv
AGENT_SETTING_CONFIG=settings.openai.toml
OPENAI_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
# 百炼控制台中创建的 API Key
OPENAI_API_KEY=your-dashscope-api-key  # pragma: allowlist secret
MODEL_NAME=qwen-plus
```

API Key 按地域绑定，需与 `OPENAI_BASE_URL` 的地域一致（上例为北京）。阿里云目前推荐使用业务空间专属域名 `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`（业务空间 ID 见控制台“业务空间详情”）；上例中的现有域名仍可正常使用。

DeepSeek 等其他兼容 OpenAI API 的服务配置方式相同：将 `OPENAI_BASE_URL`、`OPENAI_API_KEY` 和 `MODEL_NAME` 替换为对应服务的地址、API Key 和模型名称即可。

**4. 提问与社区**：Discord 在中国大陆可能无法访问，可以使用 [GitHub Discussions](https://github.com/cuga-project/cuga-agent/discussions)。

## 从源码开发

只有在需要修改 CUGA 本身、运行测试或试用仓库自带示例时，才需要克隆仓库：

```bash
git clone https://github.com/cuga-project/cuga-agent.git
cd cuga-agent
uv sync --python 3.12
test -f .env || cp .env.example .env
```

编辑 `.env`，设置模型提供商和 API Key。如使用千问，请用上文第 3 步中的配置替换其中默认的 Groq 配置。

如果在源码目录中使用 PyPI 镜像，请注意：

- 使用 `UV_DEFAULT_INDEX` 环境变量，不要在项目根目录新建 `uv.toml`，否则 `pyproject.toml` 中的 `[tool.uv]` 配置会被忽略。
- 更换索引后，uv 会重新解析依赖并改写 `uv.lock`，请勿提交该改动。
- torch 和 torchvision 仍从 `pyproject.toml` 中指定的 PyTorch CPU 索引（download.pytorch.org）下载，不经过该镜像。

更多命令和开发说明见[英文 README](../../README.md#develop-from-source) 和[贡献指南](../../CONTRIBUTING.md)。

## 基准测试

AppWorld 基准测试结果（**IBM CUGA + GLM-5.3-Flash**）：Test-Normal 任务目标完成率（TGC）为 93.5%，Test-Challenge 为 92.8%。WebArena 总体成功率为 61.7%（[论文](https://arxiv.org/abs/2510.23856)）。完整数据见[英文 README](../../README.md#strong-benchmark-foundations)。

## 了解更多

- [英文 README](../../README.md)：完整功能介绍、Python SDK、Kubernetes 部署
- [文档站（英文）](https://docs.cuga.dev)
- [CUGA Apps](https://github.com/cuga-project/cuga-apps)：基于 CUGA 构建的示例应用

欢迎分享企业用例、报告问题或贡献集成：[提交 Issue](https://github.com/cuga-project/cuga-agent/issues/new/choose) · [贡献指南](../../CONTRIBUTING.md)
