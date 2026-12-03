from typing import ClassVar

from maibot_sdk import Field, PluginConfigBase


class PluginSettings(PluginConfigBase):
    __ui_label__: ClassVar[str] = "插件"
    enabled: bool = Field(default=True, description="启用插件；还需开启自动转发")
    config_version: str = Field(default="1.0.0", description="配置版本")


class ForwardSettings(PluginConfigBase):
    __ui_label__: ClassVar[str] = "自动化搬屎"
    active: bool = Field(default=False, description="配置完成后打开，开始处理新收到的图片", json_schema_extra={"label": "自动转发"})
    platform: str = Field(default="qq", description="聊天平台")
    source: str = Field(default="", description="兼容旧配置；请在插件扩展“搬史与禁言”的下拉菜单选择。保存多群选择后本项不再生效。", json_schema_extra={"label": "旧版来源群（兼容）"})
    target: str = Field(default="", description="兼容旧配置；请在插件扩展“搬史与禁言”的下拉菜单选择。保存多群选择后本项不再生效。", json_schema_extra={"label": "旧版目标群（兼容）"})
    rules: str = Field(default="", max_length=12000, description="旧配置兼容项；请在“搬史与禁言”页制定规则。该页保存后优先生效。", json_schema_extra={"label": "筛选规则", "x-widget": "textarea"})
    interval_seconds: float = Field(default=5.0, ge=1, le=3600, description="两次发送尝试的最小间隔（秒）", json_schema_extra={"label": "发送间隔"})
    max_image_mb: int = Field(default=8, ge=1, le=16, description="超过大小限制跳过并记录日志，避免占用过多内存", json_schema_extra={"label": "单张图片大小上限（MB）"})


class Settings(PluginConfigBase):
    plugin: PluginSettings = Field(default_factory=PluginSettings)
    forward: ForwardSettings = Field(default_factory=ForwardSettings)
