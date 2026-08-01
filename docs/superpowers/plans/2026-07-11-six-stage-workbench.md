# 六阶段资质整理工作台 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** 将现有 HTML DEMO 重做为简洁的六阶段本地资质整理工作台。

**Architecture:** 使用单文件 HTML/CSS/JavaScript 实现静态交互原型，阶段状态集中在一个数据模型中，由统一的 renderStage 函数切换内容。Playwright 脚本验证关键入口、分支行为和布局。

**Tech Stack:** HTML5, CSS, JavaScript, Playwright, Chrome

---

### Task 1: Workflow acceptance test
**Files:** Create web-demo/tests/demo-workflow.cjs
- [ ] Write assertions for initialization, five business stages, both merge inputs, seal selection, stamping and archive.
- [ ] Run against current demo and confirm failure because six-stage controls are absent.

### Task 2: Six-stage workbench
**Files:** Modify web-demo/index.html
- [ ] Restore sidebar and workbench layout.
- [ ] Add initialization plus five business steps.
- [ ] Implement the branch at file merge and converge at seal selection.
- [ ] Keep A4 validation inside the file merge/preparation stage.
- [ ] Implement demo interactions and archive-gated workspace clearing.

### Task 3: Browser verification
**Files:** Update web-demo/desktop.png and web-demo/mobile.png
- [ ] Run the acceptance test and confirm all assertions pass.
- [ ] Check desktop and mobile overflow, image loading, click flows and console errors.
- [ ] Open the final HTML in Chrome.
