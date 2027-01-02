# MyAPS API - 开发者指南

本文档为代码助手（如华为云CodeArts代码智能体）提供项目开发所需的关键信息，包括构建命令、代码风格指南和最佳实践。

## 项目概述

MyAPS API 是一个基于FastAPI的企业级数据操作平台，支持数据清洗、监控、WebSocket通信和定时任务调度。

**技术栈：**
- **后端框架**: FastAPI (>=0.110.0)
- **异步服务器**: Uvicorn (>=0.29.0)
- **数据库ORM**: Tortoise-ORM (>=1.1.7)
- **数据验证**: Pydantic (>=2.0.0)
- **前端**: 原生HTML/JS + Bootstrap CSS

## 统一日志系统

项目使用统一的日志系统（`globalobjects/logger/`），替代原有的logger.py和logger_v2.py。

### 特性
- 异步写入，不阻塞业务线程
- 多目标输出（控制台、文件、数据库、WebSocket）
- 敏感信息自动脱敏
- 日期前缀文件轮转
- API完全向后兼容

### 使用方法
```python
from globalobjects import logger

# 基本日志
logger.debug("调试信息")
logger.info("普通信息")
logger.warning("警告信息")
logger.error("错误信息")
logger.exception("异常信息")  # 自动捕获异常堆栈

# 业务便捷方法
logger.success("推送数据", "单号001", "共5条")
logger.fail("查询失败", "表A", "连接超时")
logger.start("同步任务", "账套A01")
logger.stop("同步任务", "账套A01")
logger.query("用户表", count=100)
logger.insert("日志表", count=50)

# 配置
logger.set_level("DEBUG")
logger.set_db_initialized(True)
```

### 环境变量配置
```bash
LOG_LEVEL=INFO              # 日志级别
LOG_DIR=logs               # 日志目录
TO_CONSOLE=true            # 输出到控制台
TO_FILE=true               # 输出到文件
TO_DATABASE=true           # 写入数据库
LOG_STACK_TRACE=true       # 是否启用调用栈追踪（默认 true）
```

### 模块组成
- 入口：`globalobjects/logger.py`（统一日志系统入口，兼容旧 API）
- 实现：`globalobjects/logger/` 包（core.py、handlers/、router.py、queue.py 等）

## 分布式锁系统

项目实现了基于Redis的分布式锁机制，用于解决MySQL死锁问题。

### 特性
- 基于Redis SET NX EX原子操作，确保互斥性
- Lua脚本安全释放锁，防止误删他人的锁
- 支持上下文管理器（async with），自动管理锁生命周期
- 自动过期和降级策略
- 锁键名安全验证，防止注入攻击

### 使用方法

#### 基本使用
```python
from apps.common.utils.distributed_lock import DistributedLock

# 方式1：手动获取和释放
lock = DistributedLock("my_resource", timeout=30)
if await lock.acquire(max_wait=10.0):
    try:
        # 执行需要加锁的操作
        pass
    finally:
        await lock.release()

# 方式2：使用上下文管理器（推荐）
async with DistributedLock("my_resource").lock(max_wait=10.0) as acquired:
    if acquired:
        # 执行需要加锁的操作
        pass
    else:
        # 获取锁失败的处理
        raise Exception("无法获取锁")
```

#### 存储过程调用集成
```python
from globalobjects.db_manager import DbManager

db_manager = DbManager(connection)

# 启用分布式锁的存储过程调用
result = await db_manager.call_stored_procedure(
    procedure_name="SupplyConvertMOByE2A",
    params_list=[["PL001", "MO001", "E2A", "", "", "test"]],
    use_distributed_lock=True  # 启用分布式锁
)
```

### 配置参数
```bash
DISTRIBUTED_LOCK_TIMEOUT=200         # 锁超时时间（秒），默认200，范围[5, 300]，需覆盖存储过程最坏重试耗时
DISTRIBUTED_LOCK_RETRY_INTERVAL=0.1  # 锁获取重试间隔（秒），默认0.1，范围[0.01, 1.0]
DEFAULT_MAX_CONCURRENT=1             # 默认最大并发数，范围[1, 10]
DEFAULT_WAIT_TIMEOUT=60              # 默认等待超时时间（秒），默认60，范围[5.0, 60.0]
```

### 降级策略
- Redis不可用时自动降级为无锁模式
- 记录WARNING级别日志
- 不影响业务执行

### 并发控制优化
- `max_concurrent`: 从2降低到1，减少并发冲突
- `wait_timeout`: 从10秒增加到15秒，增加等待时间
- 并发槽位使用Redis INCR原子操作，消除TOCTOU竞态条件

## 构建和运行命令

### 开发环境运行
```bash
# 启动开发服务器（默认端口8001）
./scripts/dev_server.sh start

# 查看状态
./scripts/dev_server.sh status

# 停止服务
./scripts/dev_server.sh stop

# 重启服务
./scripts/dev_server.sh restart

# 查看日志
./scripts/dev_server.sh logs
./scripts/dev_server.sh logs -f  # 实时查看

# 清除Python缓存
./scripts/dev_server.sh clear_cache
```

### 直接运行
```bash
# 使用uvicorn
uvicorn main:app --host 0.0.0.0 --port 8000

# 带热重载
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### Docker 运行

#### 方式一：Docker Compose 部署（推荐）

**生产部署（从 Gitea Registry 拉取）：**
```bash
# 使用 Gitea Registry 镜像（host 网络模式）
DOCKER_IMAGE=gitea.chaoge.xyz/chaoge/myaps-api:master docker-compose up -d

# 查看状态
docker-compose ps

# 查看日志
docker-compose logs -f

# 停止服务
docker-compose down
```

**本地构建部署：**
```bash
# 本地构建并部署
docker-compose up -d --build

# 重新构建特定服务
docker-compose build app
docker-compose up -d app
```

**镜像说明：**
- Gitea Registry 镜像：`gitea.chaoge.xyz/chaoge/myaps-api:master`
- 本地镜像：`myaps_api:latest`
- 网络模式：全部使用 `host` 模式，统一通过 `localhost` 访问各服务
- 配置文件挂载：自动根据 `.env` 中的 `PROJECT_DIR` 挂载对应租户配置目录

#### 方式二：Docker Run 部署

```bash
# 启动 Redis（host 网络模式）
docker run -d \
  --name myaps_redis \
  --network host \
  -v redis_data:/data \
  redis:7-alpine \
  redis-server --appendonly yes

# 启动 PostgreSQL（host 网络模式）
docker run -d \
  --name myaps_postgres \
  --network host \
  -e POSTGRES_USER=postgres \
  -e POSTGRES_PASSWORD=your_password \
  -e POSTGRES_DB=appsmith \
  -v postgres_data:/var/lib/postgresql/data \
  postgres:16-alpine

# 启动 App（host 网络模式）
docker run -d \
  --name myaps-api \
  --network host \
  -v $(pwd)/logs:/app/logs \
  -v $(pwd)/storage:/app/storage \
  -v $(pwd)/project_files/${PROJECT_DIR}:/app/project_files/${PROJECT_DIR} \
  --env-file .env \
  gitea.chaoge.xyz/chaoge/myaps-api:master
```

#### 方式三：单独构建
```bash
# 构建镜像
docker build -t myaps-api .

# 运行容器（不推荐，缺少依赖服务）
docker run -p 8000:8000 myaps-api
```

### 生产部署
```bash
# 使用Gunicorn
gunicorn main:app -w 4 -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:8000

# 使用配置文件
gunicorn -c scripts/deploy/gunicorn.conf.py main:app
```

## 测试命令

### 运行所有测试
```bash
# 在项目根目录运行
python -m pytest tests/ -v

# 或直接使用pytest
pytest tests/ -v
```

### 运行单个测试文件
```bash
# 测试分布式锁
python -m pytest tests/test_distributed_lock.py -v

# 测试业务键校验
python -m pytest tests/test_business_key_validation.py -v

# 测试 MDS 依赖传播
python -m pytest tests/test_mds_dependency_propagation.py -v

# 测试调度器任务ID稳定性
python -m pytest tests/test_scheduler_stable_job_id.py -v
```

### 运行单个测试类/方法
```bash
# 测试特定的测试类
python -m pytest tests/test_distributed_lock.py::<测试类名> -v

# 测试特定的测试方法
python -m pytest tests/test_distributed_lock.py::<测试类名>::<测试方法名> -v
```

### 测试标记
项目使用pytest标记：
- `@pytest.mark.asyncio` - 异步测试标记
- 无其他特殊标记

### 测试覆盖率（如需要）
```bash
# 安装pytest-cov
pip install pytest-cov

# 运行测试并计算覆盖率
pytest --cov=. --cov-report=html tests/
```

## 代码风格指南

### Python代码风格
项目遵循PEP 8标准，但没有配置正式的lint工具。建议遵循以下约定：

#### 导入顺序
```python
# 1. 标准库导入
import os
import sys
from pathlib import Path

# 2. 第三方库导入
from fastapi import FastAPI, APIRouter
from pydantic import BaseModel
import pandas as pd

# 3. 本地应用导入
from core.app import create_app
from core.settings import PORT
from apps.io_api.routers import rt as io_rt
```

#### 命名约定
- **变量/函数**: `snake_case`
- **常量**: `UPPER_CASE_WITH_UNDERSCORES`
- **类名**: `PascalCase`
- **模块/包**: `snake_case`
- **私有成员**: `_private_variable` 或 `__really_private`

#### 类型提示
使用Python类型提示：
```python
from typing import Optional, List, Dict, Any

def process_data(
    data: List[Dict[str, Any]],
    config: Optional[Dict] = None
) -> Dict[str, Any]:
    """处理数据的函数文档字符串"""
    pass
```

#### FastAPI特定约定
1. **路由函数**: 使用异步(async/await)
2. **Pydantic模型**: 使用BaseModel派生
3. **API响应**: 统一返回JSON格式
4. **错误处理**: 使用FastAPI异常处理器

#### 数据库相关
- **表名**: `snake_case` (如 `t_material_staging`)
- **列名**: `PascalCase` (如 `MaterialNo`)
- **注意**: 数据库字段名大小写敏感

### API设计规范

#### 路由定义
```python
from fastapi import APIRouter, Depends, HTTPException

router = APIRouter(prefix="/api", tags=["materials"])

@router.post("/upload", response_model=UploadResponse)
async def upload_materials(
    data: UploadRequest,
    db_name: str = Query(..., description="数据库名称")
):
    """上传物料数据"""
    pass
```

#### 请求/响应模型
```python
from pydantic import BaseModel
from typing import Optional

class UploadRequest(BaseModel):
    file_content: str
    file_name: str
    overwrite: bool = False

class UploadResponse(BaseModel):
    success: bool
    message: str
    data: Optional[Dict] = None
    meta: Optional[Dict] = None
```

#### API字段名
- **POST字段名**: 使用小写格式 (如 `file_content`, `db_name`)
- **Query参数**: 使用snake_case (如 `db_name`, `overwrite`)
- **路径参数**: 使用snake_case (如 `{material_id}`)

### 错误处理

#### HTTP状态码
- `200`: 成功
- `400`: 请求参数错误
- `401`: 未授权
- `403`: 禁止访问
- `404`: 资源不存在
- `500`: 服务器内部错误

#### 错误响应格式
```json
{
    "success": false,
    "error": {
        "code": "VALIDATION_ERROR",
        "message": "字段验证失败",
        "details": {
            "field_name": "具体错误信息"
        }
    }
}
```

#### 数据获取方法异常约定

数据获取方法（如 `ApsPayloadSponsor.get_supplymo_detaildata`）在获取失败时**抛出 `Exception`**，而非隐式返回 `None`。

**约定**：
- 失败分支 `raise Exception(f"[{supplyno}] API返回错误: {message}")`，消息内含业务键与错误原因
- 方法内部已 `logger.fail` 记录一次，调用方无需重复记录
- 调用方通过外层 `except Exception` 统一兜底，调用 `mo_release_failed` 标记失败

**调用方处理方式**：
- `client.py`（{{ 租户文件夹名称 }}）：异常传播到外层 `except Exception`，以"处理请求时出错"统一处理
- `mino_ime.py` / `yonyou_tplus.py`：通过 `asyncio.gather(..., return_exceptions=True)` + `isinstance(x, Exception)` 捕获后重新抛出，由外层 `except Exception` 兜底

**业务字段校验留在调用方**：方法只负责取数，不校验业务字段（如日期是否为空）。业务校验由编排层（如 `handle_pl_status_a2e`）负责，避免取数方法越界承担业务校验职责。

#### 路径参数白名单校验

**约定**：所有 `supplyno` / `itemno` 等业务键路径参数路由，必须在路由层走公共校验函数 `_reject_if_invalid_business_key(value, field_label)`（定义于 `apps/io_api/routers.py`），非法字符直接返回 400，不进入内部函数。

**原因**：
- `db_query` 的 `filter_string` 是纯字符串 WHERE，无参数化通道，components 内部拼接存在 SQL 注入风险
- 防范对象是外部调用者，校验应放路由层（信任边界），内部函数信任内部调用者（如 DB 查出的工单号），不再二次校验
- 内部已有的 `build_safe_condition` / `build_safe_filter` 转义保留作纵深防御，不冲突

**用法**：
```python
bad = _reject_if_invalid_business_key(supplyno, "工单号")
if bad:
    return bad
```

**合法字符集**：`^[A-Za-z0-9_.\-]+$`（字母、数字、下划线、点、连字符），覆盖工单号/供应号/工序号常见格式（如 `MO001`、`2100-011-300`、`A1`）。`itemno="..."` 是约定占位符（表示不限制工序），校验放行。

**已接入路由**：
- `DELETE /t_supply/{supplyno}`（delete_supply）
- `GET /v_supply_mo/{supplyno}`（get_mo_by_supplyno）
- `GET /v_orderwc/{supplyno}`（get_orderwc）
- `GET /v_mo_demand/{supplyno}`（get_mo_demand）
- `DELETE /t_confirm/{supplyno}/{itemno}`（delete_workreport，含 itemno 校验）

**新增路由时**：若路径参数含业务键，必须接入此校验，避免遗漏。

### 日志记录
项目使用loguru或原生logging：
```python
from globalobjects import logger

logger.info("操作成功")
logger.warning("警告信息")
logger.error("错误信息", exc_info=True)
```

## 项目结构

```
myaps_api/
├── apps/                    # 应用模块
│   ├── common/             # 通用模块（monitor监控、help帮助、utils工具）
│   ├── data_opt/           # 数据操作模块（components连接器、mds主数据同步、utils）
│   └── io_api/             # I/O API模块
├── core/                   # 核心组件
│   ├── app.py             # FastAPI应用工厂
│   ├── database.py        # 数据库配置（含DatabaseInitManager初始化管理）
│   ├── lifespan.py        # 应用生命周期管理
│   ├── settings.py        # 应用设置
│   ├── task_manager.py    # 定时任务管理
│   ├── routes_register.py # 路由注册
│   ├── openapi.py         # OpenAPI文档配置
│   ├── websocket.py       # WebSocket管理
│   └── middleware.py      # 中间件
├── globalobjects/          # 全局对象管理（logger日志、db_manager、db_pool连接池、globalconst）
├── scripts/               # 脚本目录
│   ├── dev_server.sh     # 开发服务器管理
│   ├── deploy/           # 部署配置
│   └── migrate/          # 数据库迁移
├── static/               # 静态文件（monitor监控面板、mds主数据页面）
├── project_files/        # 租户配置目录（按PROJECT_DIR区分子目录）
├── storage/             # 数据存储
├── tests/               # 测试文件
├── docs/                # 项目文档（maintenance维护指南、spec规格、archive归档）
├── .env                 # 环境变量配置
├── main.py              # 应用入口
└── requirements.txt     # 依赖包
```

## 开发工作流

### 1. 环境设置
```bash
# 创建虚拟环境（如不存在）
python -m venv venv

# 激活虚拟环境
source venv/bin/activate  # Linux/Mac
venv\Scripts\activate     # Windows

# 安装依赖
pip install -r requirements.txt
```

### 2. 代码规范检查
项目目前没有配置lint工具，建议添加以下工具：

**可选配置（如需要）：**
```bash
# 安装格式化工具
pip install black isort ruff

# 代码格式化
black .
isort .
ruff check --fix

# 类型检查（如需）
pip install mypy
mypy .
```

### 3. 运行测试
```bash
# 运行所有测试
pytest tests/

# 运行特定模块测试
pytest tests/test_distributed_lock.py

# 运行带详细输出
pytest -v

# 运行并输出覆盖率
pytest --cov=. --cov-report=html
```

### 4. 代码提交前检查
1. 确保测试通过
2. 检查代码格式（如配置了lint工具）
3. 更新相关文档
4. 验证API接口

## 数据库操作

### 迁移脚本
```bash
# 数据库迁移
python scripts/migrate/auto_migrate.py

# Tortoise-ORM迁移
python scripts/migrate/migrate_with_tortoise.py
```

### 模型定义
```python
from tortoise.models import Model
from tortoise import fields

class MaterialStaging(Model):
    """物料暂存表"""
    id = fields.IntField(pk=True)
    MaterialNo = fields.CharField(max_length=50)
    MaterialName = fields.CharField(max_length=255)
    # 注意：列名使用PascalCase
    
    class Meta:
        table = "t_material_staging"  # 表名使用snake_case
```

## 前端约定

### HTML/JS约定
1. **样式**: 使用Bootstrap 5.x
2. **图标**: 使用Bootstrap Icons (`bi-*`)
3. **字体**: 整个页面统一使用等宽字体
4. **布局**: 偏好卡片布局而非列表布局
5. **颜色**: 特定颜色使用十六进制值（如`#ff9300`）

### 错误提示
1. **布局**: 横版布局，错误类型横向排列
2. **样式**: 统一错误高亮提示样式
3. **交互**: 手型光标用于可交互元素，插入光标用普通指针

### 验证规则显示
- 必填字段、枚举字段、业务规则块左右排列
- 内容在每个块内垂直分布
- 必填星号紧贴字段名右侧

### 列配置自动生成（`config_generator.py`）
前端表格列配置由 `_generate_columns_from_proto()` 从 `proto_model._meta.fields_map` 自动生成，`title` 取字段 `description`，列顺序跟随模型字段定义顺序。`_TABLES_COLUMNS_CONFIG` 仅维护例外：
- `override`：列属性覆盖（title/sortable/readOnly/width/after 等）
- `exclude`：该表隐藏字段列表（显式维护，含审计字段）

**约定**：新增审计字段（如 `sys_user`/`sys_date`/`sys_stamp`/`vid`/`treeno`）到某 `proto_model` 时，**必须同步在该表 `exclude` 里追加**，否则会直接暴露到前端列。反之，未来想开放某审计字段显示，从 `exclude` 移除即可。

## 部署配置

### 环境变量
复制`.env.example` 文件并按实际环境配置：
```bash
cp .env.example .env
```

#### 应用配置
```bash
PORT=8000                    # 生产环境端口（开发环境默认 8001）
HOST=0.0.0.0
LOG_LEVEL=INFO
TIMEZONE=Asia/Shanghai       # 时区，使用 IANA 格式（兼作容器 TZ 值；避免 +8 在 POSIX TZ 语义下符号反转）
GUNICORN_WORKERS=1           # Worker进程数（建议保持1，多进程监控数据会失真）
GUNICORN_TIMEOUT=360         # 超时时间（秒），需覆盖定时任务最长执行耗时
```

#### 安全配置（可选）
```bash
# API_KEY=your-api-key-here          # API密钥，设置后非公开接口需要认证
# IP_WHITELIST=127.0.0.1,192.168.1.* # IP白名单，支持通配符、范围和CIDR
ENABLE_ROUTE_GUARD=true              # 路由守卫，拦截未注册路径返回404（默认开启）
```

#### 数据库配置
**MySQL（业务数据库 - 多账套支持）：**
```bash
MYAPS_DB_HOST=localhost
MYAPS_DB_PORT=3333
MYAPS_DB_USER=your_db_user
MYAPS_DB_PASSWORD=your_db_password
MYAPS_DB_SET=db1,db2         # 多账套数据库列表，逗号分隔
MYAPS_MAIN_DB=db1            # 主账套数据库
```

**PostgreSQL（Staging 清洗数据库）：**
```bash
THIS_DB_HOST=localhost
THIS_DB_PORT=5432
THIS_DB_USER=postgres
THIS_DB_PASSWORD=your_password
THIS_DB_NAME=appsmith        # Staging 数据库名
```

#### Redis 配置
```bash
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_PASSWORD=              # 可选
```

#### 功能开关
```bash
TURNON_BINLOG_LISTENER=False  # 是否启用 binlog 监听
TRUNON_SCHEDULER=False        # 是否启用定时任务调度
```

#### Staging 模式配置
```bash
STAGING_DB_NAME=--s           # 用于数据清洗模式的特殊数据库标识（默认--s）
                              # 当 db_name 参数为此值时，启用 PostgreSQL 清洗流程
```

#### 项目配置
```bash
PROJECT_DIR={{ 租户文件夹名称 }}            # 租户项目目录名（对应 project_files/ 下的子目录）
PROJECT_JSON=dev              # 配置文件名（不含.json 后缀）
HOST_DEPLOY_DIR=/opt/myaps_api  # 宿主机部署绝对路径（docker-compose bind-mount源路径）
                               # 必须与docker-compose.yml实际所在目录一致，否则容器重建后挂载错误导致数据"丢失"
```

#### Docker 部署/运维配置（可选）
```bash
# COMPOSE_PROJECT_NAME=myaps_api  # 与docker-compose.yml的name/container_name插值同源，多套并存或改租户时覆盖
# APP_CONTAINER_NAME=myaps_api    # 仅Docker部署时生效，控制om页面容器自定位与旁路重建
```

### Gunicorn配置
生产环境通过 `.env` 的 `GUNICORN_WORKERS` / `GUNICORN_TIMEOUT` 控制（建议 Workers=1，超时360秒以上以覆盖定时任务）：
```bash
gunicorn -c scripts/deploy/gunicorn.conf.py main:app
```

## 监控和调试

### 监控功能
- HTTP请求监控（`HTTPMonitorMiddleware`）
- 资源使用监控
- 数据库监控（binlog监听）
- 定时任务监控

### 调试技巧
1. 使用`scripts/dev_server.sh logs -f`实时查看日志
2. 检查`logs/`目录下的日志文件
3. 使用FastAPI自动生成的API文档（`/docs`和`/redoc`）

## 轻量运维（OM）模块

`static/monitor/om.html` 提供轻量运维页面，后端实现位于 `apps/common/monitor/routers.py`。

### 功能
- **配置文件管理**：查看/编辑租户配置（project_files/ 下的 JSON），支持行数标尺
- **部署更新**：支持从 Gitea Registry 拉取新镜像重建容器、tar 包上传离线部署、bundle 部署冲突对齐
- **容器自定位**：通过 `COMPOSE_PROJECT_NAME` / `APP_CONTAINER_NAME` 定位本服务容器，支持旁路重建（修复容器内重建中断问题）
- **权限预检**：拦截权限不足的远程升级
- **鉴权机制**：challenge-response + session token，管理员密码动态读取（兼容 NSSM 服务场景）

### 注意
- 监控面板重启服务功能已下线，统一迁移至 OM 页原地重启入口
- 部署告警会落盘，`.env` 写入后自动回读校验

### 监控运维缺失项（待补，按优先级）

> 这些是当前监控/运维体系**已知缺口**，未实现。后续做监控增强时按此清单补，避免重复评估。

| 优先级 | 缺失项 | 现状 | 建议做法 |
|---|---|---|---|
| **P0** | 配置变更 Diff 预览 | `save_config_file` 纯覆盖写（[routers.py](apps/common/monitor/routers.py)），改之前不知改了啥 | 保存前调 `difflib.unified_diff` 生成旧 vs 新对比，前端确认才真写；旧值实时从磁盘读，**不强制每版全量存档** |
| **P1** | 配置历史版本回滚 | 误改 `.env`/`project.json` 后无后悔药 | SQLite 表 `config_change_log(ts, actor, kind, old_snapshot)`，每个 kind 只留最近 10 份全量，更早的只留 diff 摘要 |
| **P1** | db-admin 写操作回滚 | action 结构化 UPDATE/DELETE 直接 commit，无 undo；误写主账套数据无后悔药 | **框架自动生成反向操作，租户无需定义 undo 函数**：①执行前逐行 SELECT 当前值存 before image（SQLite 表 `db_admin_undo(ts, actor, table_name, action_id, key_json, before_json)`）；②UPDATE 类回滚 = 把 before_json 旧值写回，DELETE 类回滚 = 整行重新 INSERT；③前端动作成功后显示「↩ 撤销本次」按钮；④边界：回滚时对比当前值，已被他人修改则提示人工确认 |
| **P1** | 资源趋势图 | resource 只有当前快照，看不到劣化曲线 | 复用 SQLite 历史采样画 24h 趋势 |
| **P2** | 一键诊断包导出 | 出问题要手动各处截图 | 打包 logs/health/resource/db 状态 + 审计导出 |

### 告警出口（Reminder 体系）

- **两头原则落地**：通用层 `globalobjects/reminder.py` 只界定告警种类（`RemindType`）和冷却去重（7200s），**出口完全由租户注入**。
- **租户接入方式**：在 `project_files/{租户}/remind.py` 实例化 `QqEmailReminder` / `TencentSmsReminder`，调 `regist_to_manager([...])` 注册要接收的告警类型。示例见 [JYHDXS/remind.py](project_files/JYHDXS/remind.py) 的注释块。
- **bus vs ops 分工**：`bus_reminder` 挂 `@event_batch_handler` 负责业务数据同步结果（binlog→ERP 推送）；`ops_reminder` 才是 monitor 运维告警出口（资源/DB/binlog）。**不要混注册**。
- **未注册 = 静默丢弃**：`trigger_remind` 无任何回调时直接返回，不报错、不影响面板运行——没配 remind 的租户安全。

## 主账套数据管理（db-admin）

`/monitor/db-admin` 提供主账套（`MYAPS_MAIN_DB`）表浏览 + 预设批量改功能。后端 [apps/common/monitor/db_admin_actions.py](apps/common/monitor/db_admin_actions.py)，前端 [static/monitor/db-admin.html](static/monitor/db-admin.html) + [static/monitor/js/db-admin.js](static/monitor/js/db-admin.js)。

### 设计约定

**Class Based 设计**：每张可管理表 = 一个 `TableBaseAdmin` 子类，注册到 `_TABLE_REGISTRY`。配置收敛到类里，不加新表不碰核心代码。

```python
class SupplyAdmin(TableBaseAdmin):
    orm_model = TSupply                          # 用于读列元信息、业务键
    columns = ["SupplyNo", "Status", ...]        # 显示哪些列+顺序（list，见下方 columns 约定）
    query = [...]                                 # 查询类动作（只读，自动生成独立页签）
    action = [...]                                # 批量写动作（按钮触发，见下方 for_query）
```

**query 与 action 分离**（重要）：
- `query`（查询类）：只读，自动生成独立页签，懒加载执行 SQL 返回行集
- `action`（批量写类）：按钮触发，挂在某个 query 页签上，对该 query 展示的行批量改库
- 两者不再混用 `kind` 字段，从所在列表推断类型

**for_query 字段**（action 每项必填）：
- `List[str]`，值为 query 的 id 列表
- 表示这个 action 只在哪些 query 页签出现
- 引用的 query id 必须存在，启动时校验（引用不存在直接抛错拒绝启动）

**action 没有 build**（重要）：
- action 不配 `build` SQL，候选行直接复用对应 query 的展示结果（前端回传 `candidate_keys`）
- action 只写 `set` 字典（列名→新值，结构化 UPDATE）或 `do: "DELETE"`（结构化删除）+ `for_query`；旧的 `apply_sql`/`apply_values` 已废弃，启动检测到直接拒启动
- **审计列不由 db-admin 维护**：框架不自动追加 `Sys_Date=NOW()`，`set` 也不允许包含审计列（sys_user/sys_date/sys_stamp/vid/treeno 等，大小写不敏感）与 ORM 未知列，启动校验直接报错
- 后端 dry-run 用 keys 反查数据库预览，确认写入时按 keys 逐行 UPDATE/DELETE（rowcount≠1 计入 failed）
- 若未来要"对全表执行"，单独建一个无 WHERE 的 query 供 action 挂靠（不要给 action 加 build）

**columns 约定**：
- 是 `List[str]`（不是 dict），只决定显示哪些列 + 顺序
- 列宽不在这里配，前端弹性自适应（Tabulator `fitDataStretch` + `maxWidth` + 换行）
- title 自动从 ORM 字段 `description` 取
- **空 `columns = []` 或不声明** → 自动从 ORM 派生全部字段列名（跳过审计字段 `sys_user/sys_date/sys_stamp/vid/treeno`）
- query 项可选 `columns: List[str]` 精确指定该页签显示列，不写则继承类级 columns
- **query 的显示列（显式配置或类级继承）必须覆盖该表全部业务键**——候选行由前端回传给批量 action 定位，缺键则该页签上的 action 必然无法发起（启动时校验）

**业务键（candidate_keys）**：
- 复用 `DbManager._get_conflict_fields()`，返回数据库列名（PascalCase）
- 批量 action 的 WHERE 条件用完整业务键（联合键全用），不依赖"最后一列单独唯一"

**query 后端分页（page_size = 每页行数，唯一可追溯配置项）**（重要）：
- `build` 返回的是 **WHERE 片段**二元组 `(where_sql, where_params)`，不是完整 SQL；SELECT/FROM/ORDER BY/LIMIT 全由框架装配（旧完整 SQL 格式启动校验直接拒启动）
- 翻页请求带 `page`（从 1 起）→ 后端 `LIMIT {page_size} OFFSET {(page-1)*page_size}`，并实时 `COUNT(*)` 同口径下发精确 `total`；每页行数由后端配置 `page_size` 决定，不由前端传
- 页码钳位：`offset >= total` 且 `page > 1` 时后端钳到末页重查并在响应回传实际 `page`，前端同步修正 `state.page`（兼顾写库后行退出结果集与深翻页大 OFFSET 防护）
- `total` 是精确 COUNT、翻页可看全，**不存在截断**：query 分页路径 `truncated` 恒 False（字段保留仅为兼容），前端不再显示「已达预览上限」
- filter 统一走后端：query 页签的 `filterable` 列即后端过滤白名单，列名越界直接 400，值走参数化 `LIKE %s` 且 `\ % _` 转义，与表数据页签同口径（前端已无内存过滤）

**前端勾选状态以业务键为标识**：
- `querySelectedRows[actionId] = Set<rowKey>`，rowKey = `JSON.stringify(业务键值数组)`（[db-admin.js](static/monitor/js/db-admin.js) `rowKey()`）
- **不要用行号/数组下标做勾选标识**——数据重载后行集会变、行号重新从 1 编号，旧勾选集合会撞到新行造成"误勾选、误写库"
- **后端分页下勾选跨页累积**：`loadQueryAction` 翻页/重查**不清理**勾选（缓存只有当前页，清理会误删其他页勾选）；action 候选 `pendingKeys` 直接从 rowKey 反解（按 `table_keys` 列序还原 `{列: 值}` dict，不依赖缓存行对象）；全选语义为「全选当前页」
- 写库成功后由 `showResult` 确认分支清空 action `for_query` 关联的**全部** query 页签勾选（需在 `closeActionPanel` 置空 currentAction 之前取 for_query）；后端本就按 keys 反查 + 逐行 rowcount 校验，陈旧勾选不会误写


### 新增一张可管理表

1. 在 [db_admin_actions.py](apps/common/monitor/db_admin_actions.py) 仿 `SupplyAdmin` 建子类
2. 声明 `orm_model`、`columns`、`query`、`action`
3. 注册到 `_TABLE_REGISTRY`
4. 在 [static/monitor/index.html](static/monitor/index.html) MySQL 卡片加入口按钮（可选）

### 鉴权

独立于 om.html 的自有体系（账号取自 `peg_main.t_user`，非 ADMIN_PASSWORD）：

- **登录**：`POST /db-admin/auth/login` 查 t_user（User+Password+Active='Y'）校验，签发 `secrets.token_hex(32)` 存进程内存 `_DBADMIN_SESSIONS`，TTL 15 天。前端共享模块 `static/monitor/js/dbadmin-auth.js`（`DbAdminAuth`）存 localStorage，写请求自动带 `X-DbAdmin-Token`，401 清 token 并弹登录遮罩（`body.logging-in` 隐藏主内容，冷启动与运行期同口径）。
- **接口路由鉴权**：db-admin 自身接口走 `await _require_dbadmin_auth(request)`（返回用户名供审计）；token 有效性由公共 `_dbadmin_validate(token)` 判定，含**每小时回查 t_user** 的吊销路径（账号删除/停用即失效，回查异常时放行不踢线）。
- **监控写操作全局依赖**：`routers.py` 的 `monitor` router 挂了 `Depends(_dbadmin_auth_dependency)`——`/monitor/api/*` 的 **POST/PUT/DELETE 要求鉴权**（登录入口/健康探针在 `_DBADMIN_AUTH_EXEMPT_PATHS` 放行）；**只读 GET 放行匿名**（监控面板常开展示）。
- **分区鉴权（双向隔离）**：写操作按路径分区——`_OM_HIGH_RISK_PREFIXES`（`/deploy/*`、`/restart`、`/config-files/*`）**只认 `X-Om-Token`**，拒绝 `X-DbAdmin-Token`（防止 t_user 账号调部署/重启/改 .env）；其他写路径（清告警/清事件/触发定时任务等）两种 token 都认（兼容）。即：OM 密码碰不了主账套数据，t_user 账号碰不了部署/重启。
- **前端共享模块**：`static/monitor/js/dbadmin-auth.js` 提供 `DbAdminAuth.fetch()/login()/showLogin()/doLogin()`，index.html 与 db-admin.html 共用；token 存 localStorage（key: `dbadmin_token`），TTL 15 天；导航栏显示 `👤 用户名 · 剩 N 天 ⏻`。
- **MDS 页面鉴权**：`staging_routers.py` 在导入期给 `rt` 追加全局依赖 `Depends(_mds_auth_dependency)`（`rt.dependencies.append`，必须在路由创建循环之前执行；装饰时快照继承，之后 include 的子 router 也覆盖）。`/api/mds/*` 页面操作要求 `X-DbAdmin-Token`；豁免仅限外部推送形态（POST 单段路径且精确命中 `STAGING_TABLE_CONFIG` key）；鉴权失败落审计 `mds_auth_failed`。
- **MDS 迁移分区（一次性 OM 凭证）**：迁移执行类路径（`/migrate/check-permission|diff|execute`，`_MDS_OM_ONLY_PATH_SUFFIXES`）只认 `X-Om-Token`（复用 monitor 双钥匙分区口径，DDL 高危同级），db-admin token 不放行；`drift-status`/`versions` 只读提示通道走 db-admin token。前端经共享桥 `static/mds/js/mds-fetch-bridge.js` 注入：OM token 只存内存变量（页面刷新即失效、口令与 token 均不落 storage），401 即作废下次操作重新弹窗输入口令。
- **多 worker 约束**：session 是单进程内存 dict，`GUNICORN_WORKERS` 必须保持 1；横向扩展前需把 session 迁 Redis。

### 租户运行时扩展（client.py 猴子补丁）

租户不需改主代码，在 `project_files/{租户}/client.py` 里用基类提供的 `append_query` / `append_action` 类方法，往**已有的** Admin 子类上追加页签和动作（运行时执行，非改类定义）。

**机制**：client.py 在 FastAPI lifespan 启动时被 `importlib.import_module`，模块级的 append 调用随即执行，赶在 HTTP 接口对外服务前完成注册。

```python
# project_files/ZEST/client.py
from apps.common.monitor.db_admin_actions import SupplyAdmin

# 1) 追加 query 页签（build 必须返回 (where_sql, where_params) 二元组，不是完整 SQL！）
SupplyAdmin.append_query({
    "id": "zest_query_x",
    "label": "ZEST专属查询",
    "params": [],
    "page_size": 100,
    "filterable": ["SupplyNo", "Status"],
    "order_by": "Type DESC",              # 可选，排序片段
    "build": lambda p: (
        "Type=%s",                         # WHERE 片段（不写 SELECT/FROM/ORDER BY）
        ["ST"],          # ← 第二个元素才是 params；缺它会 "too many values to unpack"
    ),
    "columns": ["SupplyNo", "Status"],   # 必须覆盖全部业务键
})

# 2) 追加批量 action（set 字典，或 do: "DELETE" 删除；审计列不写）
SupplyAdmin.append_action({
    "id": "zest_reset",
    "label": "ZEST还原",
    "for_query": ["zest_query_x"],        # 必填，引用已存在的 query id
    "set": {"Status": "CRE"},             # 列名必须在 ORM 字段内且非审计列；DELETE 时不配 set
})

# 行内 action（row_only=True 时不显示顶部批量按钮，只在每行末尾「操作」列显示）
SupplyAdmin.append_action({
    "id": "zest_reset_single",
    "label": "单行还原",
    "for_query": ["zest_query_x"],
    "row_only": True,                      # 行内按钮模式
    "row_when": [[("Status", "=", "CRE")]],  # 三层结构：外层 OR，中层 AND，内层 tuple；不满足条件的行按钮置灰禁用（仍显示）
    "set": {"Status": "CRE"},
})
```

**row_only / row_when（可选）**：
- `row_only: True`：该 action 不在顶部批量按钮区出现，改为在每行末尾「操作」列渲染行内按钮，点击只对当前行生效（复用 dry-run 模态框）；row_only 的 action 不允许带 `required` 参数（行内执行无参数表单，运行期必然 400，启动校验直接拦截）
- `row_when`：三层条件结构 `[[(col, op, val), ...], ...]`，**纯前端显示逻辑，不进 SQL、不参与后端过滤**
  - 外层 list：多个条件组之间 OR（任一组满足即按钮可用）
  - 中层 list：组内多个条件之间 AND（全部满足）
  - 内层 tuple：原子条件 `(列名, 运算符, 值)`
  - 运算符支持：`=`、`!=`、`>`、`>=`、`<`、`<=`、`in`、`like`（后端 `_ALLOWED_ROW_OPS` 白名单，写错直接拒启动；前端对未知运算符 fail-closed 禁用按钮）
  - `>`、`>=`、`<`、`<=` 按 `Number` 比较，非数值（如日期字符串）NaN 恒 false，**不适用于日期条件**（用 `=`/`in`/`like`）
  - 列名必须在该表 ORM 字段内**且在 `for_query` 引用的每个 query 的显示列内**（行数据只有显示列，越界列前端拿空值误判，启动校验拦截）
  - 不配置 = 所有行按钮均可用；不满足条件的行按钮**显示但禁用**（置灰，非隐藏）

**防呆（基类方法内置，append 当下 fail-fast）**：
- query/action 的 `id` 必填，且不可与已有项冲突（撞了直接 ValueError 拒启动）
- action 的 `for_query` 必填且引用的 query 必须已存在
- query 显示列必须覆盖该表全部业务键（与启动校验同一套 `_validate_one_admin`）
- action 不能「既无 `set`/`do` 也无 `before`/`after` 钩子」——否则执行个寂寞（校验在 `_validate_one_admin`，启动与 append 同一套规则）
- `row_when` 结构/运算符白名单/列名（ORM 字段 + for_query 显示列）与 `row_only`+required 参数冲突，均在 `_validate_one_admin` 启动/append fail-fast

**action 钩子（before/after，可选）**：action 配置可带 `before: async fn(ctx)` / `after: async fn(ctx, result)`，`ctx` 为 `ActionContext`（含 `conn / action_id / table_name / keys / apply_values（set 值清单）/ params / admin_cls`）。

```python
async def zest_before(ctx):    # 事务内、内置 UPDATE 循环之前
    # 可在 ctx.conn 上 SELECT 预检或补写 SQL；抛异常 → rollback + 400 返回前端
    ...

async def zest_after(ctx, result):   # 已 commit 之后
    # result = {"success": n, "failed": [...]}；异常只记日志，不影响主流程返回
    ...

SupplyAdmin.append_action({
    "id": "zest_reset_with_hook",
    "for_query": ["zest_query_x"],
    "set": {"Status": "CRE"},
    "before": zest_before,
    "after": zest_after,
})
```

**set 可不配（纯钩子 action）**：不写 `set` 且非 `do: "DELETE"` = 跳过内置写库循环，完全由 before/after 钩子接管（钩子可在 ctx.conn 上发任意 SQL，包括 INSERT）。此时 `before`/`after` 至少要给一个；`do: "DELETE"` 时前端按钮强制红色并加「永久删除」二次确认。

**dry-run（confirm=False）阶段两个钩子都不跑**——只是预览候选行，无副作用。

**conn 状态约定**：before 阶段 conn 处于事务内（可与内置 UPDATE 同事务提交）；after 阶段已 commit，租户在 conn 上的后续操作用自行负责其副作用（独立隐式提交）。

**安全边界**：钩子是租户写的任意 async Python 函数（能发网络请求/读写文件），必须假定租户为可信部署方，不是开放平台。钩子约定必须 async，框架只 `await` 调用。

## 华为云CodeArts集成

项目已配置华为云CodeArts Doer：
- 配置文件位于`.codeartsdoer/`
- 技能配置在`.codeartsdoer/skills/`
- 规范配置在`.codeartsdoer/specs/`

## 数据库连接池管理

项目实现了增强的数据库连接池管理功能，解决连接泄漏问题。

### 功能特性

- **状态管理**：连接池生命周期状态管理（OPEN/CLOSED/REFRESHING）
- **健康检查**：定期检查连接健康状态，支持超时控制和重试机制
- **安全刷新**：刷新前标记状态，刷新后健康验证，失败时回滚
- **泄漏检测**：基于历史数据分析使用趋势，分级告警（WARNING/CRITICAL/EMERGENCY）
- **后台清理**：定期清理异常连接，处理事件循环冲突

### 使用方法

```python
from globalobjects.db_pool import get_enhanced_db_manager

# 获取增强管理器
manager = get_enhanced_db_manager("my_connection")

# 检查健康状态
health_result = await manager.check_health()
if health_result.is_healthy:
    print("连接健康")

# 获取连接（自动检查状态）
async with manager.get_connection() as conn:
    result = await conn.execute_query("SELECT * FROM users")

# 刷新连接
success = await manager.refresh_connection(fast_mode=True)

# 获取连接池状态
status = await manager.get_connection_pool_status()
print(f"使用率: {status.usage_rate}%")
```

### 启动监控

```python
from globalobjects.db_pool import start_pool_monitoring

# 启动连接池监控
await start_pool_monitoring(["db1", "db2", "db3"])
```

### 环境变量配置

```bash
USE_ENHANCED_POOL=true            # 增强连接池总开关（core/database.py 读取）
DBPOOL_USE_ENHANCED=true          # db_pool模块内部开关
DBPOOL_STATE_LOCK_TIMEOUT=10.0    # 状态锁超时时间（秒）
DBPOOL_HEALTH_CHECK_TIMEOUT=10    # 健康检查超时时间（秒）
DBPOOL_HEALTH_CHECK_SQL=SELECT 1  # 健康检查SQL语句
DBPOOL_CLEANUP_INTERVAL=300       # 后台清理任务间隔（秒）
DBPOOL_MAX_CLEANUP_TIME=30        # 单次清理最大时间（秒）
DBPOOL_MAX_CLEANUP_QUEUE_SIZE=100 # 清理队列最大大小
DBPOOL_LEAK_WARNING_THRESHOLD=80  # 泄漏警告阈值（百分比）
DBPOOL_LEAK_CRITICAL_THRESHOLD=90 # 泄漏严重阈值（百分比）
DBPOOL_LEAK_EMERGENCY_THRESHOLD=95 # 泄漏紧急阈值（百分比）
DBPOOL_LEAK_HISTORY_SIZE=100      # 泄漏检测历史数据大小
DBPOOL_LEAK_ANALYSIS_WINDOW=300   # 泄漏检测分析窗口（秒）
DBPOOL_ALERT_COOLDOWN=300         # 泄漏告警冷却时间（秒）
DBPOOL_MAX_RECOVERY_ATTEMPTS=5    # 主动恢复最大尝试次数
DBPOOL_BASE_BACKOFF=5.0           # 主动恢复重试退避基数（秒）
DBPOOL_MAX_BACKOFF=300.0          # 主动恢复重试退避上限（秒）
```

**注意**：连接池参数全部使用 `DBPOOL_` 前缀（由 `globalobjects/db_pool/config.py` 读取）；`USE_ENHANCED_POOL` 是唯一的裸名变量（由 `core/database.py` 读取的总开关）。

### 相关文档

- 模块文档：`globalobjects/db_pool/README.md`
- 使用示例：`globalobjects/db_pool/examples.py`
- 部署指南：`docs/archive/db_pool_deployment_guide.md`（历史文档已归档）

## 注意事项

1. **代码质量**: 确保新代码遵循项目现有模式
2. **API兼容性**: 修改API时保持向后兼容
3. **错误处理**: 所有API端点应有适当的错误处理
4. **日志记录**: 重要操作需记录日志
5. **测试覆盖**: 新功能应包含单元测试
6. **配置管理**: 避免硬编码，使用环境变量和配置对象
7. **数据库命名**: 表名用snake_case，列名用PascalCase，注意大小写敏感
8. **修改后端代码后必须重启服务**: 改 `apps/**` 或 `core/**` 后，dev server 不会自动热重载（uvicorn 没开 `--reload`），必须 `./scripts/dev_server.sh restart`，否则前端会看到 403/旧路由不存在的现象。
9. **Tabulator 在 flex 布局里的高度陷阱**: 表格容器必须满足以下条件，否则会出现"高度爆炸到几万 px"或"无法滚动"：
   - 父级 `display:flex; flex-direction:column`
   - 表格容器自身 `flex:1; min-height:0; overflow:hidden`
   - 若外层是 CSS Grid，必须显式声明 `grid-template-rows: minmax(0, 1fr)`，否则 implicit row 会被内容撑开
   - 初始化 Tabulator 时不要写死 `height:'100%'`，用 `requestAnimationFrame` 读父容器 `offsetHeight` 后传入
10. **ORM 主键 vs 业务键是两回事**: Tortoise 的 `_meta.pk` 一般是自增 id，而业务批量操作（如 t_supply 改 Status）的 WHERE 条件要用业务主键（SupplyNo）。项目内统一通过 `DbManager._get_conflict_fields()` 拿到业务键列表，不要用 `_meta.pk.name`。

## 故障排除

### 常见问题

#### 1. 端口占用
**症状**：启动时提示 `Address already in use`
**解决**：修改 `.env` 中的 `PORT` 配置，或停止占用端口的进程
```bash
# 查看端口占用
lsof -i :8000

# 停止占用进程
kill -9 <PID>
```

#### 2. 数据库连接失败
**症状**：启动时提示数据库连接超时或认证失败
**解决**：
- 检查 `.env` 中的数据库配置是否正确
- 确认数据库服务已启动
- 检查防火墙规则
- MySQL 和 PostgreSQL 需分别配置

#### 3. 依赖安装失败
**症状**：`pip install` 时下载失败或编译错误
**解决**：
- 使用国内 pip 源（阿里云、清华源）
- 使用项目提供的离线包（如配置）
- 确保系统依赖已安装（gcc, libpq-dev 等）

#### 4. 权限问题
**症状**：日志或存储目录写入失败
**解决**：
```bash
# 确保目录可写
chmod -R 755 logs/ storage/
chown -R $(whoami) logs/ storage/
```

#### 5. Docker 部署问题
**症状**：容器启动失败或无法访问
**解决**：
- 确认 Docker 和 Docker Compose 版本（Docker 20.10+, Docker Compose V2）
- 检查 `.env` 文件配置是否完整
- 查看容器日志：`docker-compose logs -f app`
- 确认 host 网络模式未与其他服务冲突
- 验证配置文件挂载：`docker exec myaps-api ls /app/project_files/`

### Tortoise ORM 初始化竞态条件

**问题描述**：
启动时偶尔出现"Tortoise ORM 初始化超时"错误，即使数据库可连接。

**根本原因**：
FastAPI启动时，`register_tortoise`异步初始化与`lifespan`检查存在竞态条件：
- PostgreSQL首次连接可能需要3-5秒
- 启动事件和lifespan并行执行
- 早期请求到达时，ORM可能未完全初始化

**解决方案**（已实施）：
使用**事件驱动的智能等待机制**（非硬编码等待）：

1. **DatabaseInitManager** (`core/database.py`)
   - 事件驱动：初始化完成后主动通知等待者
   - 精确计时：记录实际初始化耗时
   - 状态追踪：监控初始化进度

2. **启动事件通知** (`core/database.py`)
   - `@app.on_event("startup")` 中标记初始化完成
   - 通知所有等待的协程

3. **智能等待** (`core/lifespan.py`)
   - 使用`asyncio.Event`而非轮询
   - 实际等待时间 = 数据库真实初始化时间
   - 超时保护：最多等待30秒

**对比传统方案**：
```python
# ❌ 旧方案：硬编码轮询
for i in range(20):  # 固定等待10秒
    await asyncio.sleep(0.5)
    if Tortoise._inited:
        break

# ✅ 新方案：事件驱动
result = await db_init_manager.wait_for_init(max_wait=30.0)
# 实际等待时间 = 数据库初始化实际耗时（通常1-3秒）
```

**相关配置**：
- `STAGING_DB_NAME`: 清洗模式数据库标识（默认`--s`）
- `THIS_DB_*`: PostgreSQL连接配置

### 调试指南
如需调试指导（如断点设置），请参考：
1. VS Code调试配置在`.vscode/`
2. 使用Python内置`pdb`模块
3. 或使用更高级的调试器如`debugpy`

---

**最后更新**: 2026-12-25  
**维护者**: MyAPS 开发团队  
**版本**: 2.1.0

## 附录：快速参考

### 核心目录
- `scripts/deploy/` - 部署配置与脚本
- `project_files/` - 租户配置目录
- `static/` - 前端静态资源

### 常用命令速查
```bash
# 开发环境
./scripts/dev_server.sh start|stop|restart|status|logs

# Docker 部署
DOCKER_IMAGE=gitea.chaoge.xyz/chaoge/myaps-api:master docker-compose up -d
docker-compose logs -f app

# 测试
pytest tests/ -v
pytest tests/test_distributed_lock.py -v
```

### 关键配置
- **开发端口**: 8001
- **生产端口**: 8000
- **Staging 标识**: `--s`
- **Gitea Registry**: `gitea.chaoge.xyz/chaoge/myaps-api:master`
- **网络模式**: host