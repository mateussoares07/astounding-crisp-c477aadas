@echo off
chcp 65001 >nul
cd /d "%~dp0\.."
echo ====================================================================
echo  GESTAO FINANCEIRA - Consulta de Contas de Agua (SAAE) e Luz (Coelba)
echo ====================================================================
echo.
echo O navegador vai abrir visivel. Se algum portal pedir CAPTCHA,
echo basta completar na janela aberta que o robo continua sozinho
echo e salva direto no site (sem gerar PDFs).
echo.
set "PROV=%~1"
if "%PROV%"=="" set "PROV=all"
python -m scrapers.sync_contas --provider %PROV% --origem local_pc
echo.
pause
