@echo off
chcp 65001 >nul
echo ========================================
echo   题库系统 - 快速部署到 GitHub
echo ========================================
echo.

REM 检查是否已初始化 Git
if not exist .git (
    echo [1/4] 初始化 Git 仓库...
    git init
) else (
    echo [1/4] Git 仓库已存在
)

echo.
echo [2/4] 添加所有文件...
git add .

echo.
echo [3/4] 提交更改...
git commit -m "准备云端部署"

echo.
echo [4/4] 推送到 GitHub
echo.
echo 请按照以下步骤操作：
echo.
echo 1. 在 https://github.com/new 创建新仓库
echo 2. 复制仓库地址（如：https://github.com/用户名/仓库名.git）
echo 3. 执行以下命令：
echo.
echo    git remote add origin 你的仓库地址
echo    git push -u origin main
echo.
echo 或者如果是首次推送：
echo    git branch -M main
echo    git remote add origin 你的仓库地址
echo    git push -u origin main
echo.
pause
