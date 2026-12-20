# remember-gemini-window-position

デスクトップ版 Google Gemini のウィンドウ位置・サイズ・最大化状態を記憶し、閉じて再度開いたときに元の位置とサイズへ自動復元する Windows 向けイベント駆動常駐スクリプトです。

## 主な特徴

- **イベント駆動・低負荷**: Win32 API（`SetWinEventHook` + メッセージループ）を `ctypes` のみで直接利用し、ポーリングなしで軽量に常駐します。
- **誤爆防止**: 対象プロセスの実行パス（`gemini.exe` かつ `\google\gemini\` 配下）とトップレベルウィンドウ属性で厳密に判定するため、Chrome / Brave / VS Code など他アプリには干渉しません。
- **正確な位置・サイズ・最大化復元**: Per-Monitor V2 DPI 対応および `GetWindowPlacement` / `SetWindowPlacement` により、高 DPI・マルチモニタ環境でもズレなく復元します。最小化状態のまま保存・復元してしまう問題や、モニタ切断時の画面外ワープも防止します。
- **再表示時のリセット対策**: Gemini 自身が再表示直後にウィンドウ位置・サイズを初期化しても、短い遅延確認で自動的に再適用します（復元完了後にユーザーが手動移動した場合は引き戻しません）。
- **二重起動防止**: 名前付き Mutex（`CreateMutexW`）で多重起動を防止します。

## 動作環境

- **OS**: Windows 10 / Windows 11
- **Python**: Python 3.10 以降
- **外部ライブラリ**: 不要（Python 標準ライブラリのみ使用）

## 使い方

### バックグラウンド常駐（通常利用）

コンソールウィンドウを表示せずに常駐させます。

```powershell
pythonw .\remember_gemini_window_position.pyw
```

### デバッグモードで動作確認

検出したイベント、保存した座標、復元結果を標準出力に表示します。終了は `Ctrl+C` で安全に行えます。

```powershell
python .\remember_gemini_window_position.pyw --debug
```

### 保存済み状態のリセット

記憶しているウィンドウ位置・サイズ・最大化状態の JSON ファイルを削除して終了します。

```powershell
python .\remember_gemini_window_position.pyw --reset
```

## スタートアップ登録の手順

PC 起動時に自動でバックグラウンド常駐させるには、ショートカットを Windows のスタートアップフォルダへ配置します。

1. `remember_gemini_window_position.pyw` を右クリックし、**「ショートカットの作成」** を選択します（Windows 11 の場合は「その他のオプションを表示」から選択）。
2. 作成したショートカットを右クリックして **「プロパティ」** を開き、リンク先が `pythonw.exe` で起動されることを確認します。必要に応じて以下のように設定します。
   - **リンク先**: `pythonw.exe "C:\path\to\remember_gemini_window_position.pyw"`（パスは実際の配置場所に合わせて変更）
   - **作業フォルダー**: `C:\path\to`
3. `Win + R` キーを押して「ファイル名を指定して実行」を開き、`shell:startup` と入力して **OK** を押します。
4. 開いたスタートアップフォルダに、作成したショートカットを移動します。

## 状態ファイルの保存先

ウィンドウの座標・サイズ・最大化状態は以下の JSON ファイルに保存され、PC 再起動後も維持されます。

```text
%LOCALAPPDATA%\remember-gemini-window\window_state.json
```

> スクリプト起動時にすでに Gemini ウィンドウが表示されている場合、ウィンドウは勝手に移動させません。保存済みファイルがまだ存在しないときのみ、現在位置・サイズを初期状態として記録します（保存済みファイルがある場合は上書きせず維持します）。

## `no-gemini-blink` との併用について

本スクリプトはタスクバーボタンの有無に依存せずトップレベルウィンドウ属性と実行ファイルパスで対象を判定します。そのため、タスクバー点滅抑止ツール `no-gemini-blink` などにより `ITaskbarList::DeleteTab` でタスクバーからボタンが消えている状態でも問題なく併用できます。

## ライセンス

[MIT License](LICENSE)
