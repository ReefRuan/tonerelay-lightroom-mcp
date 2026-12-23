# 证据与表述边界

- **预览与执行**：快速缩略图是 `unverified`，ICC/EXIF 声明不证明颜色或最新编辑状态；受控 Episode 渲染与原位操作 `render=true` 返回的 `verified_render` 都是受控图像证据。原位编辑直接观察该次操作图片，不为获取证据另建副本；`preview_error` 表示参数写入已回读但图像未验证，不代表需要重放编辑。此限制用于判断证据，普通看图不复述元数据说明。写入以逐键回读为准，如实报告 `readback_mismatches` 中被夹取、忽略或未稳定的键，不用“等效参数”掩盖。
- **实时参数**：`trlr_get_photo_settings` 返回绑定 Catalog 中指定 UUID 的完整 SDK 设置；稳定的两次读回只证明观察期间参数一致，不保证此后 UI 未变化。两次不一致时返回最新观察和 changed_during_read，不将其标为稳定或 verified。它不产生图像，色彩证据为不适用；输出的 XMP 序列化须连同遗漏字段查看，不代表 Episode 版本快照、原生导入或 XMP 回放验证。
- **前后关系**：Episode 使用 parent/base version → candidate version；`reference.jpg` 是目标参考，不是 before。由 Agent 显式选两侧并解释结果。`trlr_episode_artifact` 捕获并校验已保存渲染的源字节后回放，不请求 Lightroom；返回图像可经裁切、缩放或重编码，源渲染哈希与交付图像哈希须区分；`v0.jpg` 可作为源基准证据。图像比较与区域比较仅接受这些经过哈希校验的 Episode 渲染，不接受快速缩略图或目录文件。
- **版本参数**：`trlr_episode_diff` 只比较已保存的累计提交参数、Develop 快照与各版本回读异常，不读取实时照片、不做图像比较。重演产生的新版本仍须检查实际回读与渲染；相同提交参数不证明相同图像或原生 XMP 导入成功。
- **原位与历史**：原位操作的最新结果从操作记录和本次受控图片读取，不从旧 Episode 产物推断。图像比较、区域比较工具目前只接受 Episode 渲染；这是这些接口的范围，不是否定原位受控渲染的证据，也不是为普通调色额外创建副本的理由。
- **整体测量**：`trlr_image_measure` 是单图下采样后的确定性、手工数值表征，不是 ML embedding。`trlr_image_compare` 对两张服务器已保存图像在解码后原生尺寸测量，返回右减左差值；aligned 模式需调用方已确认同一画面与对齐。两者不共用顶层 schema，也不保证同图数字相同。MAE、p95、直方图等描述该条件下的差异，不是审美评分或肤色、蒙版、跨图效果的证明。
- **色块与区域**：`trlr_color_patch_measure` 对指定 ROI 取 sRGB8 中位数；只有可追溯且条件匹配的参考值才能支持准确性解释。`trlr_digital_color_references` 只转换调用方给定的 sRGB/Lab 数值，不证明实体卡、照明或真人肤色。`trlr_color_region_compare` 在同图两个已保存版本复用基线采样坐标，须检查小框仍落在同一材质和位置；这里的 `ΔE00` 是变化量，不是准确率或调色方向。
- **白平衡**：快照中的 RAW `Temperature` K 值是处理设置，不是实测光源色温；渲染文件的 `IncrementalTemperature` 不是 K。结合相同光区的中性、肤色与风格锚点解释，不把肤色推向固定 RGB。
- **变体与 XMP**：参数变体只提交指定字段，从当前副本继承其余设置。只有继承快照一致的候选才作为固定基准的参数对照；基准变化时核对记录与实际成片，已生成候选仍可用于探索。`trlr_verify_episode_xmp` 核对实际继承基准后才验证 SDK 回放，不验证原生预设文件导入或其他照片。

- **并发与恢复证据**：reconciled_current_state 记录当前观察，不补造旧 after 或旧预览。字段增减、其他字段数值变化及请求字段不匹配分别表达；不能仅凭其他字段变化指认是 Agent 覆盖。RGB 通道差异和 Look 支持信息只是可复核事实，必须结合真实图片判断完成，不证明原生黑白模式或审美成功。

- 复核蒙版时按需请求 trlr_native_mask 的 view。按 review.images 顺序读图。estimated_mask 与 estimated_overlay 是几何示意，不能证明 Lightroom 实际覆盖。before_edit_lr 是修改前，只有 mask_off_lr 才是已核对的关闭参照。没有参照就说明缺失，不为看效果擅自关闭、重建或重放蒙版。需要精确覆盖时，在已授权且已核对照片与蒙版身份的 Lightroom 界面检查“黑底白色”叠加，结束恢复显示。
