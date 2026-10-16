#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# =====================================================================
# MSX Z80 Intelligent Disassembler (msx_disasm)
# =====================================================================
# - ROM / COM / BLOAD バイナリ対応の実行フロー解析型逆アセンブラ
# - CODE / DATA / WORK / MERGE 属性の自動分類
# - レジスタ追跡による間接参照ポインタ・ワークエリアの逆引き特定
# - MSX ROMヘッダ (ABヘッダ) および割り込みフック登録の自動検出
# - JP (HL) / JP (IX) ジャンプテーブルパターンの検出と追跡
# - CODEギャップ (未参照ブロック) の走査回収
# =====================================================================

import os
import sys
import copy
import argparse

# 外部シンボル定義モジュール (msx_symbols.py) のインポート試行
# 存在する場合は BIOS コール、システムワークエリア、フック等の公式シンボル名を自動解決する
try:
    import msx_symbols
    HAS_MSX_SYMBOLS = True
except ImportError:
    HAS_MSX_SYMBOLS = False


# =====================================================================
# 共通ユーティリティ関数
# =====================================================================
def format_asm_hex(val, width=4):
    """数値をアセンブラ表記 (例: 0100H, 0C000H) の16進文字列に変換する。

    アセンブラの文法規約上、アルファベット(A～F)で始まる16進数値は
    ラベルや識別子と誤認されるのを防ぐため先頭に '0' を付加する。
    また、負数が渡された場合は指定ビット幅でマスクして符号なし整数に正規化する。

    引数:
        val (int): 変換対象の整数値 (負数可)
        width (int): 桁数 (2: 8ビット, 4: 16ビット)

    戻り値:
        str: アセンブラ形式の16進数文字列
    """
    # 負数が渡された場合のビットマスク処理（構文エラーとなる負号出力を防止）
    if width == 2:
        val = val & 0xFF
    else:
        val = val & 0xFFFF

    hex_str = f"{val:0{width}X}"
    if hex_str[0] in "ABCDEF":
        return "0" + hex_str + "H"
    return hex_str + "H"


def signed_byte(b):
    """符号なし8ビット整数 (0～255) を符号付き整数 (-128～127) に変換する。

    相対ジャンプ (JR, DJNZ) のオフセットや、IX/IY のインデックス相対
    ディスプレースメント (+d) の計算に使用する。

    引数:
        b (int): 8ビット値 (0～255)

    戻り値:
        int: 符号付き整数 (-128～127)
    """
    return b - 256 if b >= 128 else b


def get_symbol_name(addr):
    """指定アドレスに対応する MSX 公式シンボル名 (BIOS/ワーク/フック/DOS) を取得する。

    msx_symbols モジュールが読み込まれている場合、アドレスに対応する標準シンボルを検索する。
    ドットを含むシンボル名 (例: RDSLT.CALL) はアセンブラ互換のためアンダースコアに置換する。

    引数:
        addr (int): 検索対象の16ビットメモリアドレス

    戻り値:
        str or None: シンボル名。未定義またはモジュール不在の場合は None
    """
    if not HAS_MSX_SYMBOLS:
        return None
    try:
        # BIOS エントリの検索 (0000H～3FFFH)
        if hasattr(msx_symbols, "msx_symbols_bios"):
            b_labels = msx_symbols.msx_symbols_bios.from_address(addr)
            if b_labels:
                return b_labels[0].replace(".", "_")
        # システムワークエリアの検索 (F380H～FFFFH)
        if hasattr(msx_symbols, "msx_symbols_work"):
            w_labels = msx_symbols.msx_symbols_work.from_address(addr)
            if w_labels:
                return w_labels[0].replace(".", "_")
        # 割り込み/システムフックの検索 (FD9AH～)
        if hasattr(msx_symbols, "msx_symbols_hook"):
            h_labels = msx_symbols.msx_symbols_hook.from_address(addr)
            if h_labels:
                return h_labels[0].replace(".", "_")
        # 汎用ラベルの検索
        if hasattr(msx_symbols, "search_labels"):
            labels = msx_symbols.search_labels(addr)
            if labels:
                return labels[0].replace(".", "_")
        # MSX-DOS 関連シンボルの検索
        if hasattr(msx_symbols, "search_labels_dos"):
            labels = msx_symbols.search_labels_dos(addr)
            if labels:
                return labels[0].replace(".", "_")
    except Exception:
        pass
    return None


# =====================================================================
# 定数テーブル定義
# =====================================================================
# Z80 命令デコード用 8ビットレジスタテーブル (r フィールド 000B～111B)
# 0: B, 1: C, 2: D, 3: E, 4: H, 5: L, 6: (HL), 7: A
REG8 = ["b", "c", "d", "e", "h", "l", "(hl)", "a"]

# IX レジスタプレフィックス (DDH) 時の 8ビットレジスタテーブル
# H/L の位置が IXH/IXL に置き換わり、(HL) の位置がインデックス間接 (IX+d) に置き換わる
REG8_IX = ["b", "c", "d", "e", "ixh", "ixl", "(ix+d)", "a"]

# IY レジスタプレフィックス (FDH) 時の 8ビットレジスタテーブル
# H/L の位置が IYH/IYL に置き換わり、(HL) の位置がインデックス間接 (IY+d) に置き換わる
REG8_IY = ["b", "c", "d", "e", "iyh", "iyl", "(iy+d)", "a"]

# 算術論理演算命令 (ALU) ニーモニックテーブル (ビット 3～5: 000B～111B)
# 0: ADD, 1: ADC, 2: SUB, 3: SBC, 4: AND, 5: XOR, 6: OR, 7: CP
ALU = ["add a,", "adc a,", "sub", "sbc a,", "and", "xor", "or", "cp"]

# 8ビットローテート・シフト演算命令 (CBプレフィックス) ニーモニックテーブル (ビット 3～5: 000B～111B)
# 0: RLC, 1: RRC, 2: RL, 3: RR, 4: SLA, 5: SRA, 6: SLL (未定義命令), 7: SRL
ROT = ["rlc", "rrc", "rl", "rr", "sla", "sra", "sll", "srl"]

# 代表的なMSX割り込みフックアドレス
# ゲームや常駐プログラムがタイマー割り込み(H.TIMI)やキー入力(H.KEYI)をフックする検出に使用
MSX_HOOK_ADDRS = {
    0xFD9A: "H_KEYI", 0xFD9B: "H_KEYI", # キーボード割り込みフック
    0xFD9F: "H_TIMI", 0xFDA0: "H_TIMI", 0xFDA1: "H_TIMI", # タイマー割り込みフック (毎フレーム実行)
}

# =====================================================================
# スロット・ページおよびデバイス種別定数定義
# =====================================================================
# MSX の 16KB ページ番号定義 (0～3)
PAGE_0 = 0  # 0000H～3FFFH (通常: メインBIOS ROM)
PAGE_1 = 1  # 4000H～7FFFH (通常: カートリッジROM / メガロム 窓0, 窓1)
PAGE_2 = 2  # 8000H～BFFFH (通常: カートリッジROM / メガロム 窓2, 窓3、またはRAMスロット)
PAGE_3 = 3  # C000H～FFFFH (通常: メインRAM / システムワークエリア)

# 各ページにマッピングされるデバイス種別
DEV_BIOS  = "BIOS"     # メインBIOS ROM (0000H～3FFFH: スロット0 Page 0)
DEV_BASIC = "BASIC"    # BASICインタープリタ ROM (4000H～7FFFH: スロット0 Page 1)
DEV_ROM   = "ROM"      # カートリッジROM / メガロム (読み出し専用 / マッパー書き込み)
DEV_RAM   = "RAM"      # メインRAM / 拡張RAM (読み書き可能ワークエリア)
DEV_SRAM  = "SRAM"     # カートリッジ内バックアップRAM (読み書き可能セーブデータ)
DEV_NONE  = "NONE"     # 未接続 / オープンバス

# MSX 標準スロット番号定義
SLOT_MAIN_ROM = 0      # スロット0: MAIN ROM (Page 0: BIOS, Page 1: BASIC)
SLOT_CART     = 1      # スロット1: カートリッジスロット (標準カートリッジ挿入先)
SLOT_MAIN_RAM = 3      # スロット3: メインRAM (MSX2標準構成: 全ページRAM配置可能)

# システムコール引数のメモリアクセス種別定義
ACCESS_READ  = 1  # 読み出し参照 (静的データ: DATA属性を維持)
ACCESS_WRITE = 2  # 書き込み参照 (動的バッファ・ワーク変数: WORK属性としてマーク)
ACCESS_RW    = 3  # 読み書き両用 (動的バッファ: WORK属性としてマーク)

# 引数としてメモリアドレスを取る主要な MSX BIOS / 拡張ルーチン一覧
# 書式: ルーチンアドレス: [(ポインタレジスタ名, アクセス種別, バイト長または長さ指定レジスタ名), ...]
# レジスタ追跡時、呼び出し直前のレジスタ値を解析し、アクセス種別に応じて DATA / WORK 属性を確定する
BIOS_MEM_ARGS = {
    0x005C: [("HL", ACCESS_READ, "BC")],   # LDIRVM (HL = 転送元メインRAMアドレス, DE = 転送先VRAMアドレス, BC = バイト長)
    0x0059: [("DE", ACCESS_WRITE, "BC")],  # LDIRMV (HL = 転送元VRAMアドレス, DE = 転送先メインRAMアドレス, BC = バイト長)
    0x005F: [("HL", ACCESS_READ, "BC")],   # WRTTVV (HL = 転送元文字列アドレス, BC = 長さ)
    0x00E1: [("HL", ACCESS_WRITE, 0)],     # TAPIN  (HL = カセットテープ読込バッファアドレス)
    0x00ED: [("HL", ACCESS_READ, 0)],      # TAPOUT (HL = カセットテープ書込バッファアドレス)
    0x0144: [("HL", ACCESS_RW, 0)],        # PHYDIO (非公開BIOSエントリ: ディスクセクタ読み書きバッファアドレス)
    0xFFA7: [("HL", ACCESS_RW, 0)],        # H_PHYD (PHYDIO フックルーチン)
    0x4010: [("HL", ACCESS_RW, 0)],        # DISK-ROM PHYDIO ルーチン
    0x014D: [("HL", ACCESS_READ, 32)],     # SETPLT (HL = パレットデータ配列アドレス: 16色*2バイト=32バイト)
    0x0150: [("HL", ACCESS_WRITE, 32)],    # GETPLT (HL = パレットデータ格納バッファアドレス: 16色*2バイト=32バイト)
    0x0186: [("HL", ACCESS_WRITE, 0)],     # NVBGET (HL = バックアップRAM読込格納バッファアドレス)
    0x0189: [("HL", ACCESS_READ, 0)],      # NVBSET (HL = バックアップRAM書込データ元アドレス)
    0x008D: [("HL", ACCESS_READ, 0)],      # GRPPRT (HL = グラフィック描画用文字列バッファアドレス)
}

# BDOSコールエントリ (MSX-DOS 0005H および Disk BASIC 0F37DH)
BDOS_ENTRY_ADDRS = {0x0005, 0xF37D}

# BDOSファンクション別の引数レジスタ定義
# 書式: ファンクションコード: [(引数レジスタ名, アクセス種別, バイト長または長さ指定レジスタ名), ...]
# Cレジスタに設定されたファンクションコードに応じて、ポインタ引数を保持するレジスタとアクセス種別を特定する
BDOS_ARG_REGS = {
    0x09: [("DE", ACCESS_READ, 0)],         # _STROUT: 文字列出力 (DE = '$'終端文字列アドレス)
    0x0A: [("DE", ACCESS_WRITE, 0)],        # _BUFIN : 1行入力 (DE = 入力バッファアドレス)
    0x0F: [("DE", ACCESS_RW, 37)],          # _FOPEN : ファイルオープン (DE = FCBアドレス: 37バイト)
    0x10: [("DE", ACCESS_RW, 37)],          # _FCLOSE: ファイルクローズ (DE = FCBアドレス: 37バイト)
    0x11: [("DE", ACCESS_RW, 37)],          # _SFIRST: 最初のエントリ検索 (DE = FCBアドレス: 37バイト)
    0x12: [("DE", ACCESS_RW, 37)],          # _SNEXT : 次のエントリ検索 (DE = FCBアドレス: 37バイト)
    0x13: [("DE", ACCESS_READ, 37)],        # _FDEL  : ファイル削除 (DE = FCBアドレス: 37バイト)
    0x14: [("DE", ACCESS_RW, 37)],          # _RDSEQ : シーケンシャル読み出し (DE = FCBアドレス: 37バイト)
    0x15: [("DE", ACCESS_RW, 37)],          # _WRSEQ : シーケンシャル書き込み (DE = FCBアドレス: 37バイト)
    0x16: [("DE", ACCESS_RW, 37)],          # _FMAKE : ファイル作成 (DE = FCBアドレス: 37バイト)
    0x17: [("DE", ACCESS_RW, 37)],          # _FREN  : ファイル名変更 (DE = FCBアドレス: 37バイト)
    0x1A: [("DE", ACCESS_RW, 0)],           # _SETDTA: DTAアドレス設定 (DE = 転送バッファアドレス)
    0x21: [("DE", ACCESS_RW, 37)],          # _RDRND : ランダムレコード読み出し (DE = FCBアドレス: 37バイト)
    0x22: [("DE", ACCESS_RW, 37)],          # _WRRND : ランダムレコード書き込み (DE = FCBアドレス: 37バイト)
    0x23: [("DE", ACCESS_RW, 37)],          # _FSIZE : ファイルサイズ取得 (DE = FCBアドレス: 37バイト)
    0x24: [("DE", ACCESS_RW, 37)],          # _SETRND: ランダムレコード番号設定 (DE = FCBアドレス: 37バイト)
    0x27: [("DE", ACCESS_RW, 37)],          # _WRBLK : ランダムブロック書き込み (DE = FCBアドレス: 37バイト)
    0x28: [("DE", ACCESS_RW, 37)],          # _RDBLK : ランダムブロック読み出し (DE = FCBアドレス: 37バイト)
    0x43: [("DE", ACCESS_WRITE, 64)],       # _EXPLAIN: エラー解説文字列取得 (DE = 出力バッファアドレス: 64バイト)
    0x48: [("DE", ACCESS_RW, 0)],           # _ALLOC : メモリ確保
    0x49: [("DE", ACCESS_RW, 0)],           # _FREE  : メモリ解放
    0x6B: [("DE", ACCESS_WRITE, 0)],        # _GENV  : 環境変数取得 (MSX-DOS2)
    0x6C: [("DE", ACCESS_READ, 0)],         # _SENV  : 環境変数設定 (MSX-DOS2)
    0x4B: [("HL", ACCESS_READ, 0), ("DE", ACCESS_WRITE, "B")],  # _GENV (HL = 変数名文字列アドレス, DE = 値格納バッファアドレス, B = バッファ長)
    0x4C: [("HL", ACCESS_READ, 0), ("DE", ACCESS_READ, 0)],    # _SENV (HL = 変数名文字列アドレス, DE = 設定値文字列アドレス)
}


# =====================================================================
# ログ管理クラス
# =====================================================================
class DisasmLogger:
    """逆アセンブルおよび解析ログを標準出力とログファイルに並行出力するクラス。"""

    def __init__(self, log_filepath):
        """ロガーを初期化し、指定パスのログファイルを新規作成する。

        引数:
            log_filepath (str): 出力先ログファイルのパス
        """
        self.log_filepath = log_filepath
        try:
            with open(self.log_filepath, "w", encoding="utf-8") as f:
                pass
        except IOError:
            print("[-] エラー: ログファイルの初期化に失敗しました。")

    def log(self, message):
        """メッセージをコンソールに出力し、ログファイルへ追記する。

        引数:
            message (str): 記録するログメッセージ文字列
        """
        print(message)
        try:
            with open(self.log_filepath, "a", encoding="utf-8") as f:
                f.write(message + "\n")
        except IOError:
            pass


# =====================================================================
# メモリイメージクラス (スロット・ROM/RAM完全分離版)
# =====================================================================
class BinaryImage:
    """MSX のスロット空間およびメガロムのメモリ・属性を統合管理するクラス。

    【アーキテクチャの刷新点】
    1. 物理ROMとRAM空間の完全分離:
       - 物理ROMには CODE および DATA のみが記録され、WORK属性が混入することを防止。
       - 64KBメインRAM空間 (ram_bytes) および RAM属性配列 (ram_attributes) を新設し、
         C000H～FFFFH や Page 2 のRAM切り替え領域に対する書き込み・ワーク変数を独立追跡。
    2. 仮想スロット機構の導入:
       - 16KB単位の Page 0～3 それぞれにマッピングされているデバイス種別
         (DEV_BIOS, DEV_ROM, DEV_RAM, DEV_SRAM) を slot_state として管理。
       - メガロムゲームが Page 2 (8000H～BFFFH) をRAMスロットに切り替えた場合も、
         ROM物理データへの誤書き込みを防止し、正しくRAMワークとして追跡。
    3. RAM展開コード (LDIR等) への対応:
       - ROMからRAMへのブロック転送時にRAMバッファへ内容が書き込まれ、
         RAM上で実行されるコード (RAM_CODE) の逆アセンブル・追跡を可能にする。
    """

    def __init__(self, raw_bytes, base_addr, logger, mapper=None, is_com_format=False):
        """バイナリイメージを初期化する。

        引数:
            raw_bytes (bytes or bytearray): バイナリデータ本体
            base_addr (int): メモリへの配置開始アドレス (例: 0x4000)
            logger (DisasmLogger): ログ出力用インスタンス
            mapper (MegaRomMapper, optional): メガロムマッパーインスタンス
            is_com_format (bool): MSX-DOS COM形式バイナリか否か
        """
        self.raw_bytes = bytearray(raw_bytes)
        self.logger = logger
        self.mapper = mapper
        self.is_megarom = (mapper is not None)
        self.is_com_format = is_com_format

        # 64KB メインRAM空間 (動的ワーク変数、スタック、RAM展開コード用)
        self.ram_bytes = bytearray(0x10000)
        # RAM属性配列: 64KB各アドレスの属性集合 (例: {"WORK"}, {"RAM_CODE"})
        self.ram_attributes = [set() for _ in range(0x10000)]

        # -------------------------------------------------------------
        # MSX システムワークエリアのスロット情報初期化 (BIOSブート準拠)
        # -------------------------------------------------------------
        # RAMAD0～RAMAD3 (F341H～F344H): 各ページ(0～3)のRAMが存在するスロットID (スロット3)
        self.ram_bytes[0xF341] = SLOT_MAIN_RAM
        self.ram_bytes[0xF342] = SLOT_MAIN_RAM
        self.ram_bytes[0xF343] = SLOT_MAIN_RAM
        self.ram_bytes[0xF344] = SLOT_MAIN_RAM

        # EXPTBL (FCC1H～FCC4H): 各基本スロット(0～3)が拡張スロットかどうかのフラグ
        # FCC1H (スロット0): メインROM (通常 00H: 基本スロット)
        # FCC2H (スロット1): カートリッジスロット (通常 00H: 基本スロット)
        # FCC3H (スロット2): 拡張カートリッジスロット (通常 00H)
        # FCC4H (スロット3): メインRAM (通常 80H: 拡張スロット、または00H)
        self.ram_bytes[0xFCC1] = 0x00  # MNROM / EXPTBL スロット0 (メインROM: 基本スロット0)
        self.ram_bytes[0xFCC2] = 0x00  # EXPTBL スロット1 (カートリッジ: 基本スロット1)
        self.ram_bytes[0xFCC3] = 0x00  # EXPTBL スロット2
        self.ram_bytes[0xFCC4] = 0x80  # EXPTBL スロット3 (MSX2メインRAM: 拡張スロットフラグセット)

        # -------------------------------------------------------------
        # 起動時スロット構成およびポートA8H初期値の決定
        # スロットタプル形式: ((p0_slot, p1_slot, p2_slot, p3_slot), (p0_dev, p1_dev, p2_dev, p3_dev))
        # -------------------------------------------------------------
        if self.is_megarom:
            # メガロム時: 4000H～BFFFH (32KB窓) 配置。初期状態は Page 1 と Page 2 にカートリッジを配置
            self.base_addr = 0x4000
            self.end_addr = 0xC000
            self.current_bank_state = self.mapper.get_initial_bank_state()
            self.rom_attributes = [set(["DATA"]) for _ in range(len(raw_bytes))]
            self.default_slot_state = (
                (SLOT_MAIN_ROM, SLOT_CART, SLOT_CART, SLOT_MAIN_RAM),
                (DEV_BIOS, DEV_ROM, DEV_ROM, DEV_RAM)
            )
        elif self.is_com_format:
            # MSX-DOS COM 形式: 全空間がメインRAM (スロット3)
            self.base_addr = 0x0100
            self.end_addr = 0x0100 + len(raw_bytes)
            self.current_bank_state = None
            self.rom_attributes = [set(["DATA"]) for _ in range(len(raw_bytes))]
            self.default_slot_state = (
                (SLOT_MAIN_RAM, SLOT_MAIN_RAM, SLOT_MAIN_RAM, SLOT_MAIN_RAM),
                (DEV_RAM, DEV_RAM, DEV_RAM, DEV_RAM)
            )
            # RAM空間の 0100H 以降にバイナリを展開
            self.ram_bytes[0x0100:0x0100 + len(raw_bytes)] = self.raw_bytes
        else:
            # 通常ROM / BLOAD 形式
            self.base_addr = base_addr
            self.end_addr = base_addr + len(raw_bytes)
            self.current_bank_state = None
            self.rom_attributes = [set(["DATA"]) for _ in range(len(raw_bytes))]

            if base_addr >= 0xC000:
                # Page 3 配置のRAMプログラム
                self.default_slot_state = (
                    (SLOT_MAIN_ROM, SLOT_MAIN_RAM, SLOT_MAIN_RAM, SLOT_MAIN_RAM),
                    (DEV_BIOS, DEV_RAM, DEV_RAM, DEV_RAM)
                )
            elif base_addr >= 0x8000:
                # 8000H 配置カートリッジ
                self.default_slot_state = (
                    (SLOT_MAIN_ROM, SLOT_MAIN_ROM, SLOT_CART, SLOT_MAIN_RAM),
                    (DEV_BIOS, DEV_BASIC, DEV_ROM, DEV_RAM)
                )
            else:
                # 4000H 配置 (ヘッダ検出前は 32KB または 16KB 標準として Page 1 をカートリッジROMに設定)
                p2_dev = DEV_ROM if len(raw_bytes) > 0x4000 else DEV_RAM
                p2_slot = SLOT_CART if len(raw_bytes) > 0x4000 else SLOT_MAIN_RAM
                self.default_slot_state = (
                    (SLOT_MAIN_ROM, SLOT_CART, p2_slot, SLOT_MAIN_RAM),
                    (DEV_BIOS, DEV_ROM, p2_dev, DEV_RAM)
                )

        self.current_slot_state = self.default_slot_state
        # 電源投入時の不変ブートスロット状態 (Pass 2 や再解析開始時にリセット用)
        self.boot_slot_state = self.default_slot_state

    def reset_to_boot_slot_state(self):
        """スロット状態を電源投入時の初期ブート状態にリセットする。"""
        self.default_slot_state = self.boot_slot_state
        self.current_slot_state = self.boot_slot_state

    @property
    def last_addr(self):
        """バイナリの最終バイトのアドレス (Inclusive: 包含) を返す。"""
        return self.end_addr - 1

    def configure_slot_by_header(self, header_addr):
        """検出された MSX ROM ヘッダ ('AB') の配置アドレスに基づき、初期スロット状態を再設定する。

        MSX実機BIOSのブート仕様:
        - 8000H ヘッダ (Page 2起動: Eagle Fighter等 32KB カートリッジ):
          BIOSは Page 2 のみをカートリッジスロット (スロット1) に切り替えて INIT を呼ぶ。
          Page 1 はスロット0 (BASIC ROM)、Page 3 はメインRAM。初期 A8H = 0xD0 (11_01_00_00B)。
        - 4000H ヘッダ (Page 1起動: 標準カートリッジ):
          BIOSは Page 1 をカートリッジスロット (スロット1) に切り替えて INIT を呼ぶ。
          32KB ROMの場合は Page 2 もカートリッジ、16KB ROMの場合は Page 2 はメインRAM。
        """
        if self.is_megarom or self.is_com_format:
            return

        if header_addr >= 0x8000:
            # 8000H (Page 2) 起動: Page 2 のみがカートリッジROM、Page 1 は BASIC
            self.default_slot_state = (
                (SLOT_MAIN_ROM, SLOT_MAIN_ROM, SLOT_CART, SLOT_MAIN_RAM),
                (DEV_BIOS, DEV_BASIC, DEV_ROM, DEV_RAM)
            )
            self.logger.log("[*] スロット構成初期化: 8000H起動モード (Page 2=カートリッジROM, Page 1=BASIC, 初期A8H=0D0H)")
        else:
            # 4000H (Page 1) 起動
            if len(self.raw_bytes) > 0x4000:
                # 32KB以上のROM: Page 1 と Page 2 の双方がカートリッジROM
                self.default_slot_state = (
                    (SLOT_MAIN_ROM, SLOT_CART, SLOT_CART, SLOT_MAIN_RAM),
                    (DEV_BIOS, DEV_ROM, DEV_ROM, DEV_RAM)
                )
                self.logger.log("[*] スロット構成初期化: 4000H起動 32KBモード (Page 1/2=カートリッジROM, 初期A8H=0F4H)")
            else:
                # 16KB ROM: Page 1 のみがカートリッジROM、Page 2 はメインRAM
                self.default_slot_state = (
                    (SLOT_MAIN_ROM, SLOT_CART, SLOT_MAIN_RAM, SLOT_MAIN_RAM),
                    (DEV_BIOS, DEV_ROM, DEV_RAM, DEV_RAM)
                )
                self.logger.log("[*] スロット構成初期化: 4000H起動 16KBモード (Page 1=カートリッジROM, Page 2=メインRAM)")

        self.current_slot_state = self.default_slot_state
        self.boot_slot_state = self.default_slot_state

    @staticmethod
    def get_page(addr):
        """指定16ビット論理アドレスが属する MSX のページ番号 (0～3) を返す。"""
        return (addr >> 14) & 3

    def get_slot_info(self, addr, slot_state=None):
        """指定論理アドレスの (スロット番号, デバイス種別) を返す。"""
        st = slot_state if slot_state is not None else self.current_slot_state
        page = self.get_page(addr)
        # 後方互換性: 旧形式の4要素タプルの場合はデバイスのみ返す
        if len(st) == 2 and isinstance(st[0], tuple):
            return st[0][page], st[1][page]
        else:
            return 0, st[page]

    def get_device(self, addr, slot_state=None):
        """指定論理アドレスに現在マッピングされているデバイス種別を返す。"""
        _, dev = self.get_slot_info(addr, slot_state)
        return dev

    def get_slot_number(self, addr, slot_state=None):
        """指定論理アドレスに現在マッピングされている基本スロット番号 (0～3) を返す。"""
        slot_num, _ = self.get_slot_info(addr, slot_state)
        return slot_num

    def get_port_a8_value(self, slot_state=None):
        """現在の各ページのスロット番号から、ポート A8H (PPI Port A) の読み出し値を合成する。"""
        st = slot_state if slot_state is not None else self.current_slot_state
        if len(st) == 2 and isinstance(st[0], tuple):
            slots = st[0]
            return (slots[0] & 3) | ((slots[1] & 3) << 2) | ((slots[2] & 3) << 4) | ((slots[3] & 3) << 6)
        return 0xD0  # フォールバック: 標準MSXブート値

    def set_active_bank_state(self, bank_state):
        """仮想MMUのアクティブなバンク状態を設定する。"""
        if self.is_megarom and bank_state is not None:
            self.current_bank_state = bank_state

    def set_active_slot_state(self, slot_state):
        """仮想スロットのアクティブなスロット状態を設定する。"""
        if slot_state is not None:
            self.current_slot_state = slot_state

    def to_phys(self, addr, bank_state=None, slot_state=None):
        """論理アドレスをROM物理オフセットに変換する。

        現在マッピングされているデバイスが DEV_ROM である場合のみ、
        ROM物理オフセット (0～ROM実サイズ-1) を返す。
        RAM や BIOS/BASIC がマッピングされている場合は None を返す。
        """
        dev = self.get_device(addr, slot_state)
        if dev != DEV_ROM:
            return None

        if self.is_megarom:
            st = bank_state if bank_state is not None else self.current_bank_state
            return self.mapper.to_phys_offset(st, addr)
        else:
            # 通常ROM / BLOAD: base_addr からの相対位置が物理オフセット
            if self.base_addr <= addr < self.end_addr:
                phys = addr - self.base_addr
                if 0 <= phys < len(self.raw_bytes):
                    return phys
            return None

    def is_valid_address(self, addr, bank_state=None, slot_state=None):
        """指定論理アドレスが【逆アセンブル対象バイナリの実体内部】に存在するか判定する。

        ROMカートリッジ時はROM物理データが存在するアドレスか、
        COM/BLOAD時はファイル配置アドレス範囲内かを判定する。
        バイナリ外のメインRAM (C000H～) やBIOS (0000H～3FFFH) は False を返す。
        """
        if self.is_megarom:
            dev = self.get_device(addr, slot_state)
            if dev != DEV_ROM:
                return False
            return self.to_phys(addr, bank_state, slot_state) is not None
        else:
            return self.base_addr <= addr < self.end_addr

    def is_accessible_address(self, addr, bank_state=None, slot_state=None):
        """指定論理アドレスが現在のコンテキストでアクセス可能 (ROM/RAM/BIOS) か判定する。"""
        dev = self.get_device(addr, slot_state)
        if dev == DEV_ROM:
            return self.to_phys(addr, bank_state, slot_state) is not None
        elif dev in [DEV_RAM, DEV_SRAM]:
            return 0 <= addr <= 0xFFFF
        elif dev == DEV_BIOS:
            return addr < 0x4000
        return False

    def is_rom_address(self, addr, bank_state=None, slot_state=None):
        """指定論理アドレスが現在のコンテキストで物理ROMを指しているか判定する。"""
        return self.to_phys(addr, bank_state, slot_state) is not None

    def get_byte(self, addr, bank_state=None, slot_state=None):
        """指定論理アドレスから1バイトを取得する。スロット種別に応じてROMまたはRAMからフェッチする。"""
        dev = self.get_device(addr, slot_state)
        if dev == DEV_ROM:
            phys = self.to_phys(addr, bank_state, slot_state)
            if phys is not None and phys < len(self.raw_bytes):
                return self.raw_bytes[phys]
            return 0xFF
        elif dev in [DEV_RAM, DEV_SRAM]:
            return self.ram_bytes[addr & 0xFFFF]
        elif dev == DEV_BIOS:
            # BIOS領域 (外部定義不在時はデフォルトで RET 命令コード)
            return 0xC9
        elif dev == DEV_BASIC:
            # BASIC ROM領域 (通常未参照)
            return 0xFF
        return 0xFF

    def get_word(self, addr, bank_state=None, slot_state=None):
        """指定論理アドレスからリトルエンディアン形式で2バイト (16ビット値) を取得する。"""
        b_low = self.get_byte(addr, bank_state, slot_state)
        b_high = self.get_byte((addr + 1) & 0xFFFF, bank_state, slot_state)
        return b_low | (b_high << 8)

    def write_byte_ram(self, addr, val):
        """RAM空間の指定論理アドレスに1バイトを書き込む (LDIR自己展開コード追跡用)。"""
        self.ram_bytes[addr & 0xFFFF] = val & 0xFF

    def mark_attribute(self, addr, attr, bank_state=None, slot_state=None):
        """指定論理アドレスに属性を付与する。

        ROM領域には CODE / DATA のみを記録し、WORK属性の混入を厳格に遮断する。
        WORK / BUFFER / RAM_CODE は 64KB RAM属性配列に独立して記録する。
        """
        dev = self.get_device(addr, slot_state)

        # WORK または BUFFER 属性の記録 (RAM空間専用)
        if attr in ["WORK", "BUFFER", "RAM_CODE"]:
            if dev in [DEV_RAM, DEV_SRAM] or addr >= 0xC000:
                self.ram_attributes[addr & 0xFFFF].add(attr)
            return

        # CODE または DATA 属性の記録
        if dev == DEV_ROM:
            phys = self.to_phys(addr, bank_state, slot_state)
            if phys is not None and phys < len(self.rom_attributes):
                self.rom_attributes[phys].add(attr)
        elif dev in [DEV_RAM, DEV_SRAM]:
            if attr == "CODE":
                self.ram_attributes[addr & 0xFFFF].add("RAM_CODE")
            else:
                self.ram_attributes[addr & 0xFFFF].add(attr)

    def discard_attribute(self, addr, attr, bank_state=None, slot_state=None):
        """指定論理アドレスから属性を除去する。"""
        dev = self.get_device(addr, slot_state)
        if dev == DEV_ROM:
            phys = self.to_phys(addr, bank_state, slot_state)
            if phys is not None and phys < len(self.rom_attributes):
                self.rom_attributes[phys].discard(attr)
        elif dev in [DEV_RAM, DEV_SRAM] or addr >= 0xC000:
            self.ram_attributes[addr & 0xFFFF].discard(attr)

    def has_attribute(self, addr, attr, bank_state=None, slot_state=None):
        """指定論理アドレスが特定の属性を持っているか判定する。"""
        dev = self.get_device(addr, slot_state)
        if dev == DEV_ROM:
            phys = self.to_phys(addr, bank_state, slot_state)
            if phys is None or phys >= len(self.rom_attributes):
                return False
            return attr in self.rom_attributes[phys]
        elif dev in [DEV_RAM, DEV_SRAM] or addr >= 0xC000:
            if attr == "CODE":
                return "RAM_CODE" in self.ram_attributes[addr & 0xFFFF]
            return attr in self.ram_attributes[addr & 0xFFFF]
        return False

    # --- 物理ROM直接アクセス用 API (全ROMスキャン・出力・レポート用) ---
    def is_valid_phys(self, phys_addr):
        """物理オフセットがROM実サイズ内にあるか判定する。"""
        return 0 <= phys_addr < len(self.raw_bytes)

    def get_byte_phys(self, phys_addr):
        """物理オフセットから直接1バイトを取得する。"""
        if not self.is_valid_phys(phys_addr):
            return 0
        return self.raw_bytes[phys_addr]

    def mark_attribute_phys(self, phys_addr, attr):
        """物理ROMオフセットに直接属性を付与する (CODE / DATA / MERGE)。"""
        if self.is_valid_phys(phys_addr):
            # 物理ROMには絶対に WORK 属性を付与しない
            if attr != "WORK":
                self.rom_attributes[phys_addr].add(attr)

    def discard_attribute_phys(self, phys_addr, attr):
        """物理ROMオフセットから属性を直接除去する。"""
        if self.is_valid_phys(phys_addr):
            self.rom_attributes[phys_addr].discard(attr)

    def has_attribute_phys(self, phys_addr, attr):
        """物理ROMオフセットが特定の属性を持っているか直接判定する。"""
        if not self.is_valid_phys(phys_addr):
            return False
        return attr in self.rom_attributes[phys_addr]


# =====================================================================
# Z80 命令デコーダ
# =====================================================================
class Z80InstructionDecoder:
    """仮想メモリ上の機械語データを解析し、命令長・分岐先・参照アドレス・アセンブラ文字列を生成するクラス。"""

    def __init__(self, mem: BinaryImage, is_com_format=False):
        """デコーダを初期化する。

        引数:
            mem (BinaryImage): デコード対象のメモリイメージ
            is_com_format (bool): COM形式バイナリか否か (RST 30Hの解釈判定に使用)
        """
        self.mem = mem
        self.is_com_format = is_com_format

    def decode(self, pc, get_label_fn=None):
        """プログラムカウンタ位置から1命令をデコードする。

        引数:
            pc (int): デコード開始アドレス
            get_label_fn (callable, optional): アドレスをラベル名に変換するコールバック

        戻り値:
            tuple: (
                命令バイト長 (int),
                静的分岐先アドレスリスト (list[int]),
                アセンブリニーモニック文字列 (str),
                終端命令フラグ (bool: RET/JP無条件分岐などフォールスルーしない命令の場合True),
                メモリアクセス先アドレス (int or None: (nn) 形式の絶対アクセスアドレス),
                メモリアクセスサイズ (int: 1バイトまたは2バイト),
                16ビット即値 (int or None: ld reg, nn 命令などの即値)
            )
        """
        b0 = self.mem.get_byte(pc)

        def lbl(addr):
            # 登録済みラベルがあればラベル名を返し、なければ16進表記文字列を返す
            if get_label_fn:
                return get_label_fn(addr)
            return format_asm_hex(addr)

        # -------------------------------------------------------------
        # ED プレフィックス: 拡張命令群
        # -------------------------------------------------------------
        if b0 == 0xED:
            b1 = self.mem.get_byte(pc + 1)

            # 16ビットレジスタ間接メモリアクセス: ld (nn), rp
            # 43H: ld (nn), bc / 53H: ld (nn), de / 73H: ld (nn), sp
            if b1 in [0x43, 0x53, 0x73]:
                target = self.mem.get_word(pc + 2)
                reg = {0x43: "bc", 0x53: "de", 0x73: "sp"}[b1]
                return 4, [], f"ld ({lbl(target)}), {reg}", False, target, 2, None

            # 16ビットレジスタ間接メモリアクセス: ld rp, (nn)
            # 4BH: ld bc, (nn) / 5BH: ld de, (nn) / 7BH: ld sp, (nn)
            if b1 in [0x4B, 0x5B, 0x7B]:
                target = self.mem.get_word(pc + 2)
                reg = {0x4B: "bc", 0x5B: "de", 0x7B: "sp"}[b1]
                return 4, [], f"ld {reg}, ({lbl(target)})", False, target, 2, None

            # 未定義命令: ld (nn), hl (ED 63H) - 通常の 22H と同一動作
            if b1 == 0x63:
                target = self.mem.get_word(pc + 2)
                return 4, [], f"ld ({lbl(target)}), hl ; (undocumented: ED 63H)", False, target, 2, None

            # 未定義命令: ld hl, (nn) (ED 6BH) - 通常の 2AH と同一動作
            if b1 == 0x6B:
                target = self.mem.get_word(pc + 2)
                return 4, [], f"ld hl, ({lbl(target)}) ; (undocumented: ED 6BH)", False, target, 2, None

            # I/O 命令群: in r, (c) / out (c), r (40H～7FH)
            if 0x40 <= b1 <= 0x7F:
                reg_code = (b1 >> 3) & 7
                reg_name = REG8[reg_code]
                # ビット 0～2 が 000B: in r, (c)
                if (b1 & 7) == 0:
                    # ED 70H: in (c) または in f, (c) - 入力値を保存せずフラグのみ変化させる未定義命令
                    if reg_code == 6:
                        return 2, [], "in (c) ; (undocumented: flags only)", False, None, 0, None
                    return 2, [], f"in {reg_name}, (c)", False, None, 0, None
                # ビット 0～2 が 001B: out (c), r
                elif (b1 & 7) == 1:
                    # ED 71H: out (c), 0 - ポートCに0を出力する未定義命令 (一部CMOS版ではFFH)
                    if reg_code == 6:
                        return 2, [], "out (c), 0 ; (undocumented)", False, None, 0, None
                    return 2, [], f"out (c), {reg_name}", False, None, 0, None

            # ED系 標準算術・制御・ブロック転送命令群
            ed_ops = {
                0x44: ("neg", False),          # 2の補数演算: A = 0 - A
                0x45: ("retn", True),          # NMI (ノンマスカブル割り込み) からの復帰
                0x4D: ("reti", True),          # マスカブル割り込みからの復帰
                0x46: ("im 0", False),         # 割り込みモード 0 設定
                0x56: ("im 1", False),         # 割り込みモード 1 設定
                0x5E: ("im 2", False),         # 割り込みモード 2 設定 (ベクタ割り込み)
                0x42: ("sbc hl, bc", False),   # キャリー付き16ビット減算: HL = HL - BC - CY
                0x52: ("sbc hl, de", False),   # キャリー付き16ビット減算: HL = HL - DE - CY
                0x62: ("sbc hl, hl", False),   # キャリー付き16ビット減算: HL = HL - HL - CY
                0x72: ("sbc hl, sp", False),   # キャリー付き16ビット減算: HL = HL - SP - CY
                0x4A: ("adc hl, bc", False),   # キャリー付き16ビット加算: HL = HL + BC + CY
                0x5A: ("adc hl, de", False),   # キャリー付き16ビット加算: HL = HL + DE + CY
                0x6A: ("adc hl, hl", False),   # キャリー付き16ビット加算: HL = HL + HL + CY
                0x7A: ("adc hl, sp", False),   # キャリー付き16ビット加算: HL = HL + SP + CY
                0x47: ("ld i, a", False),      # 割り込みベクタベースレジスタ I へ A を転送
                0x57: ("ld a, i", False),      # I レジスタの値を A へ転送 (フラグ変化あり)
                0x4F: ("ld r, a", False),      # DRAM リフレッシュカウンタレジスタ R へ A を転送
                0x5F: ("ld a, r", False),      # R レジスタの値を A へ転送 (フラグ変化あり)
                0x67: ("rrd", False),          # A の下位4ビットと (HL) の4ビット×2 を右ローテート
                0x6F: ("rld", False),          # A の下位4ビットと (HL) の4ビット×2 を左ローテート
                0xA0: ("ldi", False),          # ブロック転送 (インクリメント): (DE)=(HL), HL++, DE++, BC--
                0xA1: ("cpi", False),          # ブロック比較 (インクリメント): A-(HL), HL++, BC--
                0xA2: ("ini", False),          # ブロック入力 (インクリメント): (HL)=IN(C), HL++, B--
                0xA3: ("outi", False),         # ブロック出力 (インクリメント): OUT(C)=(HL), HL++, B--
                0xB0: ("ldir", False),         # 連続ブロック転送 (BC=0まで実行): (DE)=(HL)...
                0xB1: ("cpir", False),         # 連続ブロック比較 (BC=0または一致まで実行)
                0xB2: ("inir", False),         # 連続ブロック入力 (B=0まで実行)
                0xB3: ("otir", False),         # 連続ブロック出力 (B=0まで実行)
                0xA8: ("ldd", False),          # ブロック転送 (デクリメント): (DE)=(HL), HL--, DE--, BC--
                0xA9: ("cpd", False),          # ブロック比較 (デクリメント): A-(HL), HL--, BC--
                0xAA: ("ind", False),          # ブロック入力 (デクリメント): (HL)=IN(C), HL--, B--
                0xAB: ("outd", False),         # ブロック出力 (デクリメント): OUT(C)=(HL), HL--, B--
                0xB8: ("lddr", False),         # 連続ブロック転送 (デクリメント・BC=0まで実行)
                0xB9: ("cpdr", False),         # 連続ブロック比較 (デクリメント・BC=0または一致まで実行)
                0xBA: ("indr", False),         # 連続ブロック入力 (デクリメント・B=0まで実行)
                0xBB: ("otdr", False),         # 連続ブロック出力 (デクリメント・B=0まで実行)
            }
            if b1 in ed_ops:
                mnemonic, is_term = ed_ops[b1]
                return 2, [], mnemonic, is_term, None, 0, None

            # ED系 未定義命令群の網羅
            # 同一動作を行うエイリアスオペコード
            if b1 in [0x4C, 0x54, 0x5C, 0x64, 0x6C, 0x74, 0x7C]:
                return 2, [], f"neg ; (undocumented: ED {format_asm_hex(b1, 2)})", False, None, 0, None
            if b1 in [0x55, 0x65, 0x75]:
                return 2, [], f"retn ; (undocumented: ED {format_asm_hex(b1, 2)})", True, None, 0, None
            if b1 in [0x5D, 0x6D, 0x7D]:
                return 2, [], f"reti ; (undocumented: ED {format_asm_hex(b1, 2)})", True, None, 0, None
            if b1 in [0x4E, 0x66, 0x6E]:
                return 2, [], f"im 0 ; (undocumented: ED {format_asm_hex(b1, 2)})", False, None, 0, None
            if b1 == 0x76:
                return 2, [], "im 1 ; (undocumented: ED 76H)", False, None, 0, None
            if b1 == 0x7E:
                return 2, [], "im 2 ; (undocumented: ED 7EH)", False, None, 0, None

            # その他の未定義 ED シーケンスはバイト定義として出力
            return 2, [], f"db 0EDH, {format_asm_hex(b1, 2)}", False, None, 0, None

        # -------------------------------------------------------------
        # CB プレフィックス: ビット操作・ローテート・シフト命令
        # -------------------------------------------------------------
        if b0 == 0xCB:
            b1 = self.mem.get_byte(pc + 1)
            reg_idx = b1 & 7         # 対象レジスタ (0～7: B, C, D, E, H, L, (HL), A)
            bit_idx = (b1 >> 3) & 7  # 対象ビット番号 (0～7) または演算種別
            reg_str = REG8[reg_idx]

            # 00H～3FH: ローテート・シフト命令群
            if 0x00 <= b1 <= 0x3F:
                # ビット種別 6 (0110B) は未定義シフト命令 SLL (左シフトしてビット0に1をセット)
                if bit_idx == 6:
                    return 2, [], f"sll {reg_str} ; (undocumented: shift left logical)", False, None, 0, None
                return 2, [], f"{ROT[bit_idx]} {reg_str}", False, None, 0, None

            # 40H～7FH: ビットテスト命令 BIT b, r (Zフラグに反転結果を反映)
            elif 0x40 <= b1 <= 0x7F:
                return 2, [], f"bit {bit_idx}, {reg_str}", False, None, 0, None

            # 80H～BFH: ビットリセット命令 RES b, r (指定ビットを 0 にクリア)
            elif 0x80 <= b1 <= 0xBF:
                return 2, [], f"res {bit_idx}, {reg_str}", False, None, 0, None

            # C0H～FFH: ビットセット命令 SET b, r (指定ビットを 1 にセット)
            elif 0xC0 <= b1 <= 0xFF:
                return 2, [], f"set {bit_idx}, {reg_str}", False, None, 0, None

        # -------------------------------------------------------------
        # DD / FD プレフィックス: インデックスレジスタ (IX / IY) 命令
        # -------------------------------------------------------------
        if b0 in [0xDD, 0xFD]:
            pfx = "ix" if b0 == 0xDD else "iy"
            reg8_idx = REG8_IX if b0 == 0xDD else REG8_IY
            b1 = self.mem.get_byte(pc + 1)

            # 16ビット即値・メモリロード命令
            if b1 == 0x21:  # ld ix/iy, nn (4バイト)
                target = self.mem.get_word(pc + 2)
                return 4, [], f"ld {pfx}, {lbl(target)}", False, None, 0, target
            if b1 == 0x22:  # ld (nn), ix/iy (4バイト)
                target = self.mem.get_word(pc + 2)
                return 4, [], f"ld ({lbl(target)}), {pfx}", False, target, 2, None
            if b1 == 0x2A:  # ld ix/iy, (nn) (4バイト)
                target = self.mem.get_word(pc + 2)
                return 4, [], f"ld {pfx}, ({lbl(target)})", False, target, 2, None

            # 16ビット算術演算命令
            if b1 in [0x09, 0x19, 0x29, 0x39]:  # add ix/iy, rp (2バイト)
                rp = {0x09: "bc", 0x19: "de", 0x29: pfx, 0x39: "sp"}[b1]
                return 2, [], f"add {pfx}, {rp}", False, None, 0, None
            if b1 in [0x23, 0x2B]:              # inc / dec ix/iy (2バイト)
                op = "inc" if b1 == 0x23 else "dec"
                return 2, [], f"{op} {pfx}", False, None, 0, None

            # レジスタ間接ジャンプ・スタック操作
            if b1 == 0xE9:  # jp (ix) / jp (iy) (2バイト)
                return 2, [], f"jp ({pfx})", True, None, 0, None
            if b1 in [0xE1, 0xE5]:  # pop / push ix/iy (2バイト)
                op = "pop" if b1 == 0xE1 else "push"
                return 2, [], f"{op} {pfx}", False, None, 0, None
            if b1 == 0xE3:  # ex (sp), ix/iy (2バイト)
                return 2, [], f"ex (sp), {pfx}", False, None, 0, None
            if b1 == 0xF9:  # ld sp, ix/iy (2バイト)
                return 2, [], f"ld sp, {pfx}", False, None, 0, None

            # DDCB / FDCB プレフィックス: インデックス相対ビット操作・シフト命令 (4バイト命令)
            # 書式: DD CB d op / FD CB d op (オフセット d が 3 バイト目に配置される)
            if b1 == 0xCB:
                raw_d = self.mem.get_byte(pc + 2)
                d = signed_byte(raw_d)
                b3 = self.mem.get_byte(pc + 3)
                d_str = f"+{d}" if d >= 0 else f"{d}"
                bit = (b3 >> 3) & 7
                reg_code = b3 & 7
                operand = f"({pfx}{d_str})"
                b0_hex = format_asm_hex(b0, 2)
                d_hex = format_asm_hex(raw_d, 2)
                b3_hex = format_asm_hex(b3, 2)

                # シフト・ローテート命令群 (00H～3FH)
                if 0x00 <= b3 <= 0x3F:
                    rot = ROT[bit]
                    if reg_code == 6:
                        if bit == 6:
                            # SLL (未定義命令: 最下位ビットを1にして左シフト)
                            return 4, [], f"db {b0_hex}, 0CBH, {d_hex}, {b3_hex} ; sll {operand} (undocumented)", False, None, 0, None
                        return 4, [], f"{rot} {operand}", False, None, 0, None
                    else:
                        # 未定義命令: シフト結果を (IX+d) と 8ビットレジスタの双方に同時書き戻す
                        return 4, [], f"db {b0_hex}, 0CBH, {d_hex}, {b3_hex} ; {rot} {operand}, {REG8[reg_code]} (undocumented)", False, None, 0, None
                # BIT 命令群 (40H～7FH)
                elif 0x40 <= b3 <= 0x7F:
                    if reg_code == 6:
                        return 4, [], f"bit {bit}, {operand}", False, None, 0, None
                    else:
                        return 4, [], f"db {b0_hex}, 0CBH, {d_hex}, {b3_hex} ; bit {bit}, {operand} (undocumented)", False, None, 0, None
                # RES 命令群 (80H～BFH)
                elif 0x80 <= b3 <= 0xBF:
                    if reg_code == 6:
                        return 4, [], f"res {bit}, {operand}", False, None, 0, None
                    else:
                        return 4, [], f"db {b0_hex}, 0CBH, {d_hex}, {b3_hex} ; res {bit}, {operand}, {REG8[reg_code]} (undocumented)", False, None, 0, None
                # SET 命令群 (C0H～FFH)
                elif 0xC0 <= b3 <= 0xFF:
                    if reg_code == 6:
                        return 4, [], f"set {bit}, {operand}", False, None, 0, None
                    else:
                        return 4, [], f"db {b0_hex}, 0CBH, {d_hex}, {b3_hex} ; set {bit}, {operand}, {REG8[reg_code]} (undocumented)", False, None, 0, None

            # インデックス相対間接アクセス: (IX+d) / (IY+d)
            is_ind = (0x40 <= b1 <= 0xBF and (((b1 >> 3) & 7) == 6 or (b1 & 7) == 6))
            if is_ind or b1 in [0x34, 0x35, 0x36]:
                d = signed_byte(self.mem.get_byte(pc + 2))
                d_str = f"+{d}" if d >= 0 else f"{d}"
                operand = f"({pfx}{d_str})"
                if b1 == 0x34: return 3, [], f"inc {operand}", False, None, 0, None
                if b1 == 0x35: return 3, [], f"dec {operand}", False, None, 0, None
                if b1 == 0x36:
                    val = self.mem.get_byte(pc + 3)
                    return 4, [], f"ld {operand}, {format_asm_hex(val, 2)}", False, None, 0, None
                if 0x40 <= b1 <= 0x7F and b1 != 0x76:
                    dest = operand if ((b1 >> 3) & 7) == 6 else REG8[(b1 >> 3) & 7]
                    src = operand if (b1 & 7) == 6 else REG8[b1 & 7]
                    return 3, [], f"ld {dest}, {src}", False, None, 0, None
                if 0x80 <= b1 <= 0xBF:
                    return 3, [], f"{ALU[(b1 >> 3) & 7]} {operand}", False, None, 0, None

            # インデックスレジスタの半身 (IXH, IXL, IYH, IYL) を操作する未定義命令群
            if b1 in [0x24, 0x2C]:  # inc ixh/ixl / iyh/iyl (2バイト)
                r = f"{pfx}h" if b1 == 0x24 else f"{pfx}l"
                return 2, [], f"inc {r} ; (undocumented)", False, None, 0, None
            if b1 in [0x25, 0x2D]:  # dec ixh/ixl / iyh/iyl (2バイト)
                r = f"{pfx}h" if b1 == 0x25 else f"{pfx}l"
                return 2, [], f"dec {r} ; (undocumented)", False, None, 0, None
            if b1 in [0x26, 0x2E]:  # ld ixh/ixl / iyh/iyl, n (3バイト)
                r = f"{pfx}h" if b1 == 0x26 else f"{pfx}l"
                n = self.mem.get_byte(pc + 2)
                return 3, [], f"ld {r}, {format_asm_hex(n, 2)} ; (undocumented)", False, None, 0, None

            # インデックスレジスタ半身に対する 8ビット算術論理演算 (未定義命令: 2バイト)
            if 0x80 <= b1 <= 0xBF:
                s_idx = b1 & 7
                if s_idx in [4, 5]:
                    src = reg8_idx[s_idx]
                    return 2, [], f"{ALU[(b1 >> 3) & 7]} {src} ; (undocumented)", False, None, 0, None

            # インデックスレジスタ半身を含むレジスタ間ロード (未定義命令: 2バイト)
            if 0x40 <= b1 <= 0x7F and b1 != 0x76:
                d_idx = (b1 >> 3) & 7
                s_idx = b1 & 7
                if d_idx in [4, 5] or s_idx in [4, 5]:
                    dest = reg8_idx[d_idx]
                    src = reg8_idx[s_idx]
                    return 2, [], f"ld {dest}, {src} ; (undocumented)", False, None, 0, None

            # 【不具合修正】Prefix Ignored (プレフィックス無視):
            # DD/FDの直後に対象外の通常命令が来た場合、ハードウェアはDD/FDを単独で無視(1バイト消費)し、
            # 次の命令を通常通り実行する。2バイト消費して後続の境界が崩れるのを防ぐため、1バイト命令として返す。
            return 1, [], f"db {format_asm_hex(b0, 2)} ; (prefix ignored: undocumented)", False, None, 0, None

        # -------------------------------------------------------------
        # 標準 1 バイトプレフィックス命令群 (MSX 拡張 RST 含む)
        # -------------------------------------------------------------
        # 【不具合修正】MSX インタースロットコール (RST 30H / CALSLT) の安全化判定
        # 後続にスロットID(1バイト)とターゲットアドレス(2バイト)がインライン配置される特殊形式
        if b0 == 0xF7:
            # COM形式バイナリの場合、またはバイナリ範囲外で後続データが読めない場合は通常の1バイト命令としてデコード
            slot = self.mem.get_byte(pc + 1)
            target = self.mem.get_word(pc + 2)
            # スロット番号が妥当(0～3、または拡張スロットフラグ 80H～8FH)かつ非COMの場合のみ4バイト命令と判定
            is_valid_slot = (slot in [0x00, 0x01, 0x02, 0x03]) or ((slot & 0x80) and ((slot & 0x0C) >> 2) in [0, 1, 2, 3])
            if not self.is_com_format and is_valid_slot and (self.mem.is_valid_address(pc + 3) or target < 0x4000):
                return 4, [target], f"rst 30H\n    db  {format_asm_hex(slot, 2)}\n    dw  {lbl(target)}", False, None, 0, None
            else:
                return 1, [0x0030], "rst 30H", False, None, 0, None

        # 終端・制御命令
        if b0 == 0xC9: return 1, [], "ret", True, None, 0, None       # サブルーチン無条件復帰
        if b0 == 0xE9: return 1, [], "jp (hl)", True, None, 0, None  # HLレジスタ間接ジャンプ
        if b0 == 0x76: return 1, [], "halt", False, None, 0, None     # CPU一時停止 (割り込み待ち)

        # 無条件絶対ジャンプ: jp nn (3バイト)
        if b0 == 0xC3:
            target = self.mem.get_word(pc + 1)
            return 3, [target], f"jp {lbl(target)}", True, None, 0, None

        # 無条件サブルーチン呼び出し: call nn (3バイト)
        if b0 == 0xCD:
            target = self.mem.get_word(pc + 1)
            return 3, [target], f"call {lbl(target)}", False, None, 0, None

        # 条件付き絶対ジャンプ: jp cc, nn (3バイト)
        # C2H: NZ, CAH: Z, D2H: NC, DAH: C, E2H: PO, EAH: PE, F2H: P, FAH: M
        if b0 in [0xC2, 0xCA, 0xD2, 0xDA, 0xE2, 0xEA, 0xF2, 0xFA]:
            target = self.mem.get_word(pc + 1)
            cond = {0xC2: "nz", 0xCA: "z", 0xD2: "nc", 0xDA: "c", 0xE2: "po", 0xEA: "pe", 0xF2: "p", 0xFA: "m"}[b0]
            return 3, [target], f"jp {cond}, {lbl(target)}", False, None, 0, None

        # 条件付きサブルーチン呼び出し: call cc, nn (3バイト)
        # C4H: NZ, CCH: Z, D4H: NC, DCH: C, E4H: PO, ECH: PE, F4H: P, FCH: M
        if b0 in [0xC4, 0xCC, 0xD4, 0xDC, 0xE4, 0xEC, 0xF4, 0xFC]:
            target = self.mem.get_word(pc + 1)
            cond = {0xC4: "nz", 0xCC: "z", 0xD4: "nc", 0xDC: "c", 0xE4: "po", 0xEC: "pe", 0xF4: "p", 0xFC: "m"}[b0]
            return 3, [target], f"call {cond}, {lbl(target)}", False, None, 0, None

        # 無条件相対ジャンプ: jr e (2バイト)
        if b0 == 0x18:
            offset = signed_byte(self.mem.get_byte(pc + 1))
            target = (pc + 2 + offset) & 0xFFFF
            return 2, [target], f"jr {lbl(target)}", True, None, 0, None

        # 条件付き相対ジャンプ: jr cc, e (2バイト)
        # 20H: JR NZ, 28H: JR Z, 30H: JR NC, 38H: JR C
        if b0 in [0x20, 0x28, 0x30, 0x38]:
            offset = signed_byte(self.mem.get_byte(pc + 1))
            target = (pc + 2 + offset) & 0xFFFF
            names = {0x20: "jr nz,", 0x28: "jr z,", 0x30: "jr nc,", 0x38: "jr c,"}
            return 2, [target], f"{names[b0]} {lbl(target)}", False, None, 0, None

        # ループカウンタ減算相対ジャンプ: djnz e (2バイト: B = B - 1, B != 0 ならジャンプ)
        if b0 == 0x10:
            offset = signed_byte(self.mem.get_byte(pc + 1))
            target = (pc + 2 + offset) & 0xFFFF
            return 2, [target], f"djnz {lbl(target)}", False, None, 0, None

        # 絶対アドレスメモリアクセス (8ビット / 16ビット)
        if b0 == 0x32:  # ld (nn), a (3バイト: アドレス nn に A を格納)
            target = self.mem.get_word(pc + 1)
            return 3, [], f"ld ({lbl(target)}), a", False, target, 1, None
        if b0 == 0x3A:  # ld a, (nn) (3バイト: アドレス nn から A に読込)
            target = self.mem.get_word(pc + 1)
            return 3, [], f"ld a, ({lbl(target)})", False, target, 1, None
        if b0 == 0x22:  # ld (nn), hl (3バイト: アドレス nn に HL を格納)
            target = self.mem.get_word(pc + 1)
            return 3, [], f"ld ({lbl(target)}), hl", False, target, 2, None
        if b0 == 0x2A:  # ld hl, (nn) (3バイト: アドレス nn から HL に読込)
            target = self.mem.get_word(pc + 1)
            return 3, [], f"ld hl, ({lbl(target)})", False, target, 2, None

        # 16ビット即値ロード: ld rp, nn (3バイト)
        # 01H: BC, 11H: DE, 21H: HL, 31H: SP
        if b0 in [0x01, 0x11, 0x21, 0x31]:
            target = self.mem.get_word(pc + 1)
            r = {0x01: "bc", 0x11: "de", 0x21: "hl", 0x31: "sp"}[b0]
            return 3, [], f"ld {r}, {lbl(target)}", False, None, 0, target

        # 条件付き復帰: ret cc (1バイト)
        # C0H: NZ, C8H: Z, D0H: NC, D8H: C, E0H: PO, E8H: PE, F0H: P, F8H: M
        if b0 in [0xC0, 0xC8, 0xD0, 0xD8, 0xE0, 0xE8, 0xF0, 0xF8]:
            cond = {0xC0: "nz", 0xC8: "z", 0xD0: "nc", 0xD8: "c", 0xE0: "po", 0xE8: "pe", 0xF0: "p", 0xF8: "m"}[b0]
            return 1, [], f"ret {cond}", False, None, 0, None

        # スタック操作: push rp / pop rp (1バイト)
        if b0 in [0xC5, 0xD5, 0xE5, 0xF5]:  # PUSH: C5H: BC, D5H: DE, E5H: HL, F5H: AF
            r = {0xC5: "bc", 0xD5: "de", 0xE5: "hl", 0xF5: "af"}[b0]
            return 1, [], f"push {r}", False, None, 0, None
        if b0 in [0xC1, 0xD1, 0xE1, 0xF1]:  # POP : C1H: BC, D1H: DE, E1H: HL, F1H: AF
            r = {0xC1: "bc", 0xD1: "de", 0xE1: "hl", 0xF1: "af"}[b0]
            return 1, [], f"pop {r}", False, None, 0, None

        # 8ビット即値ロード: ld r, n (2バイト)
        # 06H: B, 0EH: C, 16H: D, 1EH: E, 26H: H, 2EH: L, 3EH: A
        if b0 in [0x06, 0x0E, 0x16, 0x1E, 0x26, 0x2E, 0x3E]:
            n = self.mem.get_byte(pc + 1)
            r = REG8[(b0 >> 3) & 7]
            return 2, [], f"ld {r}, {format_asm_hex(n, 2)}", False, None, 0, None

        # 8ビット即値演算: op a, n (2バイト)
        # C6H: ADD, CEH: ADC, D6H: SUB, DEH: SBC, E6H: AND, EEH: XOR, F6H: OR, FEH: CP
        if b0 in [0xC6, 0xCE, 0xD6, 0xDE, 0xE6, 0xEE, 0xF6, 0xFE]:
            n = self.mem.get_byte(pc + 1)
            op = ALU[(b0 >> 3) & 7]
            return 2, [], f"{op} {format_asm_hex(n, 2)}", False, None, 0, None

        # 直接 I/O ポート入出力 (2バイト)
        if b0 == 0xD3:  # out (n), a: ポート n に A を出力
            n = self.mem.get_byte(pc + 1)
            return 2, [], f"out ({format_asm_hex(n, 2)}), a", False, None, 0, None
        if b0 == 0xDB:  # in a, (n): ポート n から A に入力
            n = self.mem.get_byte(pc + 1)
            # ポート A8H (PPI Port A: 基本スロット選択レジスタ) の読み込みを識別
            return 2, [], f"in a, ({format_asm_hex(n, 2)})", False, None, 0, None

        # メモリ直接代入: ld (hl), n (2バイト)
        if b0 == 0x36:
            n = self.mem.get_byte(pc + 1)
            return 2, [], f"ld (hl), {format_asm_hex(n, 2)}", False, None, 0, None

        # リスタート命令: rst p (1バイト: 00H, 08H, 10H, 18H, 20H, 28H, 38H)
        # C7H: 00H, CFH: 08H, D7H: 10H, DFH: 18H, E7H: 20H, EFH: 28H, FFH: 38H
        if b0 in [0xC7, 0xCF, 0xD7, 0xDF, 0xE7, 0xEF, 0xFF]:
            rst_target = b0 & 0x38
            return 1, [rst_target], f"rst {format_asm_hex(rst_target, 2)}", False, None, 0, None

        # 8ビットレジスタ間転送: ld r, r' (1バイト: 40H～7FH、HALT(76H)を除く)
        if 0x40 <= b0 <= 0x7F:
            return 1, [], f"ld {REG8[(b0 >> 3) & 7]}, {REG8[b0 & 7]}", False, None, 0, None

        # 8ビットレジスタ演算: op a, r (1バイト: 80H～BFH)
        # 80H～87H: ADD, 88H～8FH: ADC, 90H～97H: SUB, 98H～9FH: SBC
        # A0H～A7H: AND, A8H～AFH: XOR, B0H～B7H: OR,  B8H～BFH: CP
        if 0x80 <= b0 <= 0xBF:
            return 1, [], f"{ALU[(b0 >> 3) & 7]} {REG8[b0 & 7]}", False, None, 0, None

        # 単一バイト基本命令群 (詳細解説付き)
        one_byte_ops = {
            0x00: "nop",           # 何もしない (No Operation)
            0x02: "ld (bc), a",    # BC の指すアドレスに A を格納
            0x0A: "ld a, (bc)",    # BC の指すアドレスから A に読込
            0x12: "ld (de), a",    # DE の指すアドレスに A を格納
            0x1A: "ld a, (de)",    # DE の指すアドレスから A に読込
            0x03: "inc bc",        # 16ビットインクリメント: BC = BC + 1
            0x13: "inc de",        # 16ビットインクリメント: DE = DE + 1
            0x23: "inc hl",        # 16ビットインクリメント: HL = HL + 1
            0x33: "inc sp",        # 16ビットインクリメント: SP = SP + 1
            0x0B: "dec bc",        # 16ビットデクリメント: BC = BC - 1
            0x1B: "dec de",        # 16ビットデクリメント: DE = DE - 1
            0x2B: "dec hl",        # 16ビットデクリメント: HL = HL - 1
            0x3B: "dec sp",        # 16ビットデクリメント: SP = SP - 1
            0x04: "inc b",         # 8ビットインクリメント: B = B + 1
            0x0C: "inc c",         # 8ビットインクリメント: C = C + 1
            0x14: "inc d",         # 8ビットインクリメント: D = D + 1
            0x1C: "inc e",         # 8ビットインクリメント: E = E + 1
            0x24: "inc h",         # 8ビットインクリメント: H = H + 1
            0x2C: "inc l",         # 8ビットインクリメント: L = L + 1
            0x3C: "inc a",         # 8ビットインクリメント: A = A + 1
            0x05: "dec b",         # 8ビットデクリメント: B = B - 1
            0x0D: "dec c",         # 8ビットデクリメント: C = C - 1
            0x15: "dec d",         # 8ビットデクリメント: D = D - 1
            0x1D: "dec e",         # 8ビットデクリメント: E = E - 1
            0x25: "dec h",         # 8ビットデクリメント: H = H - 1
            0x2D: "dec l",         # 8ビットデクリメント: L = L - 1
            0x3D: "dec a",         # 8ビットデクリメント: A = A - 1
            0x34: "inc (hl)",      # HL の指すメモリの値をインクリメント
            0x35: "dec (hl)",      # HL の指すメモリの値をデクリメント
            0x07: "rlca",          # A を左ローテート (ビット7をキャリーおよびビット0にコピー)
            0x0F: "rrca",          # A を右ローテート (ビット0をキャリーおよびビット7にコピー)
            0x17: "rla",           # A をキャリーを介して左ローテート
            0x1F: "rra",           # A をキャリーを介して右ローテート
            0x27: "daa",           # BCD (2進化10進) 補正演算
            0x2F: "cpl",           # A の各ビットを反転 (1の補数)
            0x37: "scf",           # キャリーフラグをセット (CY = 1)
            0x3F: "ccf",           # キャリーフラグを反転 (CY = ~CY)
            0xD9: "exx",           # 汎用レジスタ群の交換 (BC, DE, HL <=> BC', DE', HL')
            0xE3: "ex (sp), hl",   # スタックトップ (SP) と HL の交換
            0xEB: "ex de, hl",     # DE と HL の交換
            0xF3: "di",            # 割り込み禁止 (Disable Interrupts)
            0xFB: "ei",            # 割り込み許可 (Enable Interrupts)
            0xF9: "ld sp, hl",     # HL の値をスタックポインタ SP にロード
            0x08: "ex af, af'",    # アキュムレータおよびフラグの交換 (AF <=> AF')
            0x09: "add hl, bc",    # 16ビット加算: HL = HL + BC
            0x19: "add hl, de",    # 16ビット加算: HL = HL + DE
            0x29: "add hl, hl",    # 16ビット加算: HL = HL + HL (2倍)
            0x39: "add hl, sp"     # 16ビット加算: HL = HL + SP
        }
        if b0 in one_byte_ops:
            return 1, [], one_byte_ops[b0], False, None, 0, None

        # 未定義の単一バイトは db で出力
        return 1, [], f"db {format_asm_hex(b0, 2)}", False, None, 0, None

# =====================================================================
# アドレスおよびシンボル管理クラス
# =====================================================================
class AddressRegistry:
    """ラベル、シンボル名、変数サイズ、命令開始位置オフセットを集中管理するクラス。

    マルチバンク対応 (メガロム):
    ROM内のアドレスは物理ROMオフセットをキーとして管理し、異なるバンク間でのラベル衝突を防止する。
    ROM外のアドレス (RAMワークエリア、BIOSコール等) は論理アドレスでグローバル管理する。
    """

    def __init__(self, mem: BinaryImage, logger: DisasmLogger):
        """レジストリを初期化する。

        引数:
            mem (BinaryImage): メモリイメージ
            logger (DisasmLogger): ログ出力インスタンス
        """
        self.mem = mem
        self.logger = logger

        # グローバル / ROM外アドレス用マップ (addr -> ラベル名)
        self.labels = {}                    # addr -> ラベル名
        self.var_sizes = {}                 # addr -> アクセスバイト幅 (1 または 2)
        self.byte_to_instruction_start = {} # 各バイトアドレス -> そのバイトが属する命令の先頭アドレス
        self.uncalled_entries = set()       # ギャップ走査で発見された未参照エントリのアドレス集合

        # メガロム用物理オフセットマップ (phys_addr -> ラベル名)
        self.phys_labels = {}               # phys_addr -> ラベル名 (例: B01_8000H)
        self.phys_var_sizes = {}            # phys_addr -> アクセスバイト幅
        self.phys_to_instruction_start = {} # 各物理バイトオフセット -> 命令先頭物理オフセット
        self.phys_uncalled_entries = set()  # 未参照物理コードブロックの先頭オフセット集合

    def populate_instruction_map(self):
        """CODE属性が付与された全バイトについて、所属する命令の先頭アドレスへの逆引きマップを構築する。

        自己書き換えコード(SMC)で命令内の即値バイトが書き換えられる場合や、
        テーブル参照等で命令途中のアドレスが参照された場合に「LABEL + offset」表記を生成するために使用する。
        メガロム時は物理ROMの全バンクを走査して物理オフセットマップを構築する。
        """
        self.byte_to_instruction_start.clear()
        self.phys_to_instruction_start.clear()

        if self.mem.is_megarom:
            # メガロム時: 物理ROMの全バンクを走査してマップを構築
            decoder = Z80InstructionDecoder(self.mem)
            bank_size = self.mem.mapper.BANK_SIZE
            num_banks = self.mem.mapper.num_banks

            # 各バンクごとに仮想MMUを構成してデコード走査
            for bank_idx in range(num_banks):
                # バンク0は4000H、それ以外のバンクは標準的に8000Hにマップして走査
                window_base = 0x4000 if bank_idx == 0 else 0x8000
                test_state = list(self.mem.mapper.get_initial_bank_state())
                w_idx = 0 if window_base == 0x4000 else (2 if len(test_state) >= 4 else 1)
                test_state[w_idx] = bank_idx
                self.mem.set_active_bank_state(tuple(test_state))

                bank_phys_start = bank_idx * bank_size
                offset = 0
                while offset < bank_size:
                    cur_phys = bank_phys_start + offset
                    cur_pc = window_base + offset
                    if self.mem.has_attribute_phys(cur_phys, "CODE"):
                        length, _, _, _, _, _, _ = decoder.decode(cur_pc)
                        for i in range(length):
                            p = cur_phys + i
                            if self.mem.is_valid_phys(p):
                                self.phys_to_instruction_start[p] = cur_phys
                        offset += max(1, length)
                    else:
                        offset += 1
        else:
            # 通常ROM / COM / BLOAD 時: フラットな16ビット空間を走査
            pc = self.mem.base_addr
            decoder = Z80InstructionDecoder(self.mem)
            while pc < self.mem.end_addr:
                if self.mem.has_attribute(pc, "CODE"):
                    length, _, _, _, _, _, _ = decoder.decode(pc)
                    for i in range(length):
                        addr = pc + i
                        if self.mem.is_valid_address(addr):
                            self.byte_to_instruction_start[addr] = pc
                    pc += length
                else:
                    pc += 1

    def register_address(self, addr, size=0, is_code=False, is_work=False, bank_state=None, phys_addr=None):
        """指定アドレスをラベルレジストリに登録し、属性に応じたプレフィックスを割り当てる。

        メガロムの場合、addr がROM内のアドレスであれば物理ROMオフセットを算出し、
        バンク番号を冠した一意なラベル名 (例: B01_8000H, DATA_B02_8050H) を生成・登録する。

        引数:
            addr (int): 登録するメモリアドレス
            size (int): 参照時のデータ幅 (1: byte, 2: word)
            is_code (bool): コードエントリとして登録するか
            is_work (bool): ワーク変数として登録するか
            bank_state (tuple, optional): 現在のバンク状態 (論理アドレスから物理オフセット解決用)
            phys_addr (int, optional): 物理ROMオフセットが判明している場合の直接指定
        """
        # メガロム時の物理オフセット解決
        resolved_phys = None
        if self.mem.is_megarom:
            if phys_addr is not None:
                resolved_phys = phys_addr
            else:
                resolved_phys = self.mem.to_phys(addr, bank_state)

        # -------------------------------------------------------------
        # メガロムかつ ROM 領域内の場合: 物理オフセットをキーとして登録
        # -------------------------------------------------------------
        if self.mem.is_megarom and resolved_phys is not None and self.mem.is_valid_phys(resolved_phys):
            if size > 0:
                cur_sz = self.phys_var_sizes.get(resolved_phys, 0)
                if size > cur_sz:
                    self.phys_var_sizes[resolved_phys] = size

            if resolved_phys in self.phys_labels:
                return

            # 外部シンボル定義モジュールからの名称解決 (該当アドレスに公式シンボルがあれば優先)
            sym_name = get_symbol_name(addr)
            if sym_name:
                self.phys_labels[resolved_phys] = sym_name
                return

            # バンク番号の算出 (物理オフセット // バンクサイズ)
            bank_num = resolved_phys // self.mem.mapper.BANK_SIZE

            # 属性に応じた一意なラベル名の決定
            if is_code or self.mem.has_attribute_phys(resolved_phys, "CODE"):
                lbl_name = f"B{bank_num:02X}_{addr:04X}H"
            elif is_work or self.mem.has_attribute_phys(resolved_phys, "WORK"):
                lbl_name = f"WORK_B{bank_num:02X}_{addr:04X}H"
            else:
                lbl_name = f"DATA_B{bank_num:02X}_{addr:04X}H"

            self.phys_labels[resolved_phys] = lbl_name
            return

        # -------------------------------------------------------------
        # 通常ROM / COM / BLOAD、またはメガロムの ROM 外アドレス (RAM / BIOS)
        # -------------------------------------------------------------
        if size > 0:
            cur_sz = self.var_sizes.get(addr, 0)
            if size > cur_sz:
                self.var_sizes[addr] = size

        # 既に登録済みのラベルが存在する場合の属性昇格 (DATA -> WORK / CODE) 判定
        if addr in self.labels:
            current_label = self.labels[addr]
            # DATA_ で仮登録されていたが、後から書き込み (WORK) や実行 (CODE) が判明した場合は昇格
            if current_label.startswith("DATA_"):
                if is_code or self.mem.has_attribute(addr, "CODE"):
                    self.labels[addr] = f"CODE_{addr:04X}H"
                elif is_work or addr >= 0xC000 or self.mem.has_attribute(addr, "WORK"):
                    self.labels[addr] = f"WORK_{addr:04X}H"
            return

        # 外部シンボル定義モジュールからの名称解決 (BIOS / システムワーク / フック)
        sym_name = get_symbol_name(addr)
        if sym_name:
            self.labels[addr] = sym_name
            return

        # メモリ領域および属性に応じた命名規則の適用
        # 1. バイナリ外かつ C000H 以上、または Page 2 等でRAM選択中のアドレスは最優先で WORK
        if addr >= 0xC000 or (not self.mem.is_valid_address(addr, bank_state=bank_state) and addr >= 0x8000):
            self.labels[addr] = f"WORK_{addr:04X}H"
        elif not self.mem.is_valid_address(addr, bank_state=bank_state):
            # バイナリ外の前方領域 (BIOS / 拡張ROM領域等)
            self.labels[addr] = f"EXT_{addr:04X}H"
        else:
            # 2. バイナリ実体内部のアドレス (自己書き換えワークや静的データ)
            if is_code or self.mem.has_attribute(addr, "CODE"):
                self.labels[addr] = f"CODE_{addr:04X}H"
            elif is_work or self.mem.has_attribute(addr, "WORK"):
                self.labels[addr] = f"WORK_{addr:04X}H"
            elif self.mem.has_attribute(addr, "MERGE"):
                self.labels[addr] = f"DATA_{addr:04X}H"
            else:
                self.labels[addr] = f"DATA_{addr:04X}H"

    def get_label(self, addr, bank_state=None):
        """指定アドレスに対応するアセンブリ表記（ラベル名、オフセット加算式、または16進数値）を返す。

        引数:
            addr (int): 対象アドレス
            bank_state (tuple, optional): 現在のバンク状態 (メガロム時の物理解決に使用)

        戻り値:
            str: ソースコードに展開する文字列表記
        """
        # 特殊ケース: MSX の拡張スロット選択テーブル EXPTBL (FCC1H) の手前アドレス (FCC0H) は
        # アセンブラコード上で EXPTBL - 1 として表現される慣例に対応する
        if addr == 0xFCC0:
            if 0xFCC1 not in self.labels:
                self.register_address(0xFCC1)
            base_lbl = self.labels.get(0xFCC1, "EXPTBL")
            return f"{base_lbl} - 1"

        # メガロム時の物理ラベル・オフセット参照解決
        if self.mem.is_megarom:
            phys = self.mem.to_phys(addr, bank_state)
            if phys is not None and self.mem.is_valid_phys(phys):
                # 命令途中オペランド参照 (SMC等: LABEL + offset) の判定
                if phys in self.phys_to_instruction_start:
                    inst_phys = self.phys_to_instruction_start[phys]
                    offset = phys - inst_phys
                    if offset > 0:
                        if inst_phys not in self.phys_labels:
                            inst_addr = addr - offset
                            self.register_address(inst_addr, is_code=True, phys_addr=inst_phys)
                        base_lbl = self.phys_labels.get(inst_phys, f"PHYS_{inst_phys:05X}H")
                        return f"{base_lbl} + {offset}"

                # 登録済み物理ラベルが存在する場合はそれを返す
                if phys in self.phys_labels:
                    return self.phys_labels[phys]

        # 通常ROM、またはメガロムの ROM 外参照 (SMC等: LABEL + offset)
        if addr in self.byte_to_instruction_start:
            inst_start = self.byte_to_instruction_start[addr]
            offset = addr - inst_start
            if offset > 0:
                if inst_start not in self.labels:
                    self.register_address(inst_start, is_code=True)
                base_lbl = self.labels[inst_start]
                return f"{base_lbl} + {offset}"

        # グローバル / ROM外ラベルの参照
        if addr in self.labels:
            return self.labels[addr]

        # MSX メインRAMワーク領域 (C000H～) のアドレスが参照された場合、
        # 未登録であれば自動的に公式シンボルまたは WORK ラベルとして登録して返す
        if addr >= 0xC000 and not self.mem.is_rom_address(addr, bank_state=bank_state):
            self.register_address(addr, is_work=True, bank_state=bank_state)
            if addr in self.labels:
                return self.labels[addr]

        return format_asm_hex(addr)

    def get_phys_label(self, phys_addr):
        """物理ROMオフセットに対応する登録済みラベル名を返す。未登録なら None を返す。"""
        return self.phys_labels.get(phys_addr)


# =====================================================================
# 実行フロー解析クラス
# =====================================================================
class Z80FlowAnalyser:
    """実行パスのシミュレーションを行い、コード・データ・ワークエリアの属性判別とポインタ逆引きを行うクラス。"""

    def __init__(self, mem: BinaryImage, registry: AddressRegistry, logger: DisasmLogger, max_merge_limit=2):
        """フロー解析インスタンスを初期化する。

        引数:
            mem (BinaryImage): メモリイメージ
            registry (AddressRegistry): アドレス・ラベル管理レジストリ
            logger (DisasmLogger): ログ出力インスタンス
            max_merge_limit (int): WORK領域に隣接する未参照DATAをマージする上限バイト数
        """
        self.mem = mem
        self.registry = registry
        self.logger = logger
        self.max_merge_limit = max_merge_limit
        self.decoder = Z80InstructionDecoder(mem)

        # ポインタ (メモリアドレス) を保持しているRAMワークエリアのアドレス集合
        self.pointer_work_addresses = set()
        # ポインタアドレスをレジスタへロードしている命令のPC集合
        self.pointer_load_pcs = set()
        # 探索済み経路の追跡状態キー (同一状態での無限ループ解析を防止)
        self.traced_paths = set()

        # ログ重複出力防止用の管理セット
        self.logged_pointer_writes = set()
        self.logged_pointer_works = set()
        self.logged_interrupt_hooks = set()
        self.logged_jump_tables = set()
        self.logged_sys_args = set()
        # メガロム解析時、同一PC・同一書き込みによるバンク切り替えログの重複出力を抑制する管理セット
        # 保持形式: (実行PC, 書き込み先アドレス, 書き込み値, 遷移後のバンク状態タプル)
        self.logged_bank_switches = set()
        # スロット切り替えログの重複出力を抑制する管理セット
        # 保持形式: (実行PC, 切り替え種別, 遷移後のスロット状態タプル)
        self.logged_slot_switches = set()

    def analyze_flow(self, entry_points):
        """指定されたエントリポイントから実行フロー解析を実行する。

        処理順が重要な2パス構成で実行する:
        - パス 1: 全分岐の走査、レジスタへの即値ロード追跡、書き込み先ワーク領域の特定
        - パス 2: 特定されたポインタ用ワークエリアへの代入箇所を再走査し、動的参照先を確定

        引数:
            entry_points (list[int]): 解析開始アドレスのリスト
        """
        self.logged_pointer_writes.clear()
        self.logged_pointer_works.clear()
        self.logged_interrupt_hooks.clear()
        self.logged_jump_tables.clear()
        self.logged_sys_args.clear()

        # パス 1: 基本フロー走査
        self.logger.log("=" * 70)
        self.logger.log("[*] 解析 Pass 1: 実行フローおよびレジスタ・ポインタの追跡を開始...")
        self.logger.log("=" * 70)
        if hasattr(self.mem, "reset_to_boot_slot_state"):
            self.mem.reset_to_boot_slot_state()
        self._trace_from_entries(entry_points)

        # パス 2: 間接参照ポインタの再走査シミュレーション
        self.logger.log("=" * 70)
        self.logger.log("[*] 解析 Pass 2: 間接参照ポインタの再走査シミュレーション...")
        self.logger.log("=" * 70)
        self.traced_paths.clear()
        if hasattr(self.mem, "reset_to_boot_slot_state"):
            self.mem.reset_to_boot_slot_state()
        self._trace_from_entries(entry_points)

    def _trace_from_entries(self, entries):
        """エントリポイント一覧から深さ優先で静的フロー追跡を実行する。

        レジスタの値(val)とロード元命令アドレス(source_pc)を追跡し、
        間接参照 (HL), (DE), (BC), (IX+d), (IY+d) が実行された際に
        ポインタの発生元を逆引きしてシンボル登録を行う。
        """
        stack = []
        # メガロム解析時はマッパー固有の初期バンク状態 (例: KONAMIなら(0,1,0,0)) を取得する
        default_bank_state = self.mem.mapper.get_initial_bank_state() if self.mem.is_megarom else None
        default_slot_state = self.mem.default_slot_state

        for e in entries:
            # エントリの指定形式 (アドレス単体、(PC, bank_state)、(PC, bank_state, slot_state)) を柔軟に吸収
            if isinstance(e, tuple):
                if len(e) == 3:
                    entry_pc, entry_bstate, entry_sstate = e
                else:
                    entry_pc, entry_bstate = e
                    entry_sstate = default_slot_state
            else:
                entry_pc = e
                entry_bstate = default_bank_state
                entry_sstate = default_slot_state

            # 指定バンク・スロット状態において有効な領域にエントリが存在するか検証
            if self.mem.is_valid_address(entry_pc, bank_state=entry_bstate, slot_state=entry_sstate):
                stack.append((entry_pc, {
                    "bank_state": entry_bstate, # 現在の実行経路におけるアクティブなバンク状態
                    "slot_state": entry_sstate, # 現在の実行経路におけるアクティブなスロット状態
                    "regs": {
                        "BC": {"val": 0, "source_pc": None, "source_val": 0},
                        "DE": {"val": 0, "source_pc": None, "source_val": 0},
                        "HL": {"val": 0, "source_pc": None, "source_val": 0},
                        "SP": {"val": 0, "source_pc": None, "source_val": 0},
                        "IX": {"val": 0, "source_pc": None, "source_val": 0},
                        "IY": {"val": 0, "source_pc": None, "source_val": 0},
                        "A":  {"val": 0, "source_pc": None, "source_val": 0},
                        "B":  {"val": 0, "source_pc": None, "source_val": 0},
                        "C":  {"val": 0, "source_pc": None, "source_val": 0},
                        "D":  {"val": 0, "source_pc": None, "source_val": 0},
                        "E":  {"val": 0, "source_pc": None, "source_val": 0},
                        "H":  {"val": 0, "source_pc": None, "source_val": 0},
                        "L":  {"val": 0, "source_pc": None, "source_val": 0},
                        "FLAGS": {"Z": None, "CY": None},  # ゼロフラグ(Z)・キャリーフラグ(CY)
                    },
                    "mem_loads": {}, # レジスタ名 -> ロード元ワークメモリアドレス
                    "history": []    # 各実行経路に閉じた直近命令履歴
                }))

        while stack:
            pc, tracker_state = stack.pop()
            bank_state = tracker_state.get("bank_state")
            slot_state = tracker_state.get("slot_state", default_slot_state)

            # 仮想MMUおよび仮想スロットを、現在ポップした実行経路の状態に完全同期させる
            if self.mem.is_megarom:
                self.mem.set_active_bank_state(bank_state)
            self.mem.set_active_slot_state(slot_state)

            if not self.mem.is_valid_address(pc, bank_state=bank_state, slot_state=slot_state):
                continue

            # ループ検知および同一経路の枝刈り判定:
            # PC、バンク、スロットに加え、条件分岐とスロット切り替えを決定づける
            # Aレジスタの値および Zフラグの状態をキーに含め、同一状態の空回り多重実行を遮断する
            cur_a_val = tracker_state["regs"].get("A", {}).get("val", 0)
            cur_z_flag = tracker_state["regs"].get("FLAGS", {}).get("Z")
            state_key = (
                pc,
                bank_state,
                slot_state,
                cur_a_val,
                cur_z_flag,
                tracker_state["regs"]["HL"]["source_pc"],
                tracker_state["regs"]["DE"]["source_pc"],
                tracker_state["regs"]["BC"]["source_pc"]
            )
            if state_key in self.traced_paths:
                continue
            self.traced_paths.add(state_key)

            regs = copy.deepcopy(tracker_state["regs"])
            mem_loads = copy.deepcopy(tracker_state["mem_loads"])
            history = list(tracker_state["history"]) # 現在の実行経路の履歴を複製

            length, branch_targets, _, is_terminal, access_addr, access_sz, imm16 = self.decoder.decode(pc)

            # 確定した命令バイトを CODE 属性としてマーク (静的 DATA 属性から除外)
            # 現在のスロット状態を引き渡し、ROM上なら物理rom_attributes、RAM上ならram_attributesに記録
            for i in range(length):
                cur_a = pc + i
                self.mem.discard_attribute(cur_a, "DATA", bank_state=bank_state, slot_state=slot_state)
                self.mem.mark_attribute(cur_a, "CODE", bank_state=bank_state, slot_state=slot_state)

            opcode = self.mem.get_byte(pc, bank_state=bank_state, slot_state=slot_state)

            # ---------------------------------------------------------
            # スロット切り替え・参照 I/O 命令の検出 (PPI Port A / ポート A8H)
            # ---------------------------------------------------------
            # 1. ポート A8H 読み込みエミュレーション: IN A, (0A8H)
            if opcode == 0xDB:  # IN A, (n)
                port = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                if port == 0xA8:
                    val_a8 = self.mem.get_port_a8_value(slot_state=slot_state)
                    regs["A"] = {"val": val_a8, "source_pc": pc, "source_val": val_a8}
                    self.logger.log(
                        f"[+] ポート A8H (PPI Port A) 読み出しをエミュレート: PC={format_asm_hex(pc)} "
                        f"-> A={format_asm_hex(val_a8, 2)} (現在のスロット状態反映)"
                    )
            elif opcode == 0xED and self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state) == 0x78:
                # IN A, (C) で Cレジスタが A8H の場合
                if regs.get("C", {}).get("val") == 0xA8:
                    val_a8 = self.mem.get_port_a8_value(slot_state=slot_state)
                    regs["A"] = {"val": val_a8, "source_pc": pc, "source_val": val_a8}
                    self.logger.log(
                        f"[+] ポート A8H (IN A, (C)) 読み出しをエミュレート: PC={format_asm_hex(pc)} "
                        f"-> A={format_asm_hex(val_a8, 2)}"
                    )

            # 2. ポート A8H 書き込み検出: OUT (0A8H), A
            if opcode == 0xD3:  # OUT (n), A
                port = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                if port == 0xA8:
                    val_a = self._get_r8(regs, "A")
                    new_sstate = self._compute_out_a8_slot_state(slot_state, val_a)

                    is_normal_rom = (not self.mem.is_megarom and not self.mem.is_com_format)
                    # カートリッジROM全体が有効化される正規パス (Page 1=ROM, Page 2=ROM)
                    is_rom_enabled = (new_sstate[1][PAGE_1] == DEV_ROM and new_sstate[1][PAGE_2] == DEV_ROM)

                    if new_sstate != slot_state:
                        log_key = (pc, "OUT_A8", new_sstate)
                        if log_key not in self.logged_slot_switches:
                            self.logged_slot_switches.add(log_key)
                            self.logger.log(
                                f"[+] スロット切替を実行: PC={format_asm_hex(pc)} 命令=OUT (0A8H), A "
                                f"(出力値 A={format_asm_hex(val_a, 2)}) -> 新スロット状態={new_sstate[1]}"
                            )

                        if is_normal_rom:
                            if is_rom_enabled:
                                # カートリッジROM全体が接続された正規スロット状態を後続探索へ引き継ぐ
                                slot_state = new_sstate
                                self.mem.set_active_slot_state(slot_state)
                                self.mem.default_slot_state = new_sstate
                            else:
                                # 他スロット想定の分岐パス (A=00HやA=08H等) の場合、命令自体はCODEとして
                                # 記録するが、後続ゲームコードをROM切断状態で汚染しないよう正規スロットを維持
                                pass
                        else:
                            slot_state = new_sstate
                            self.mem.set_active_slot_state(slot_state)
            elif opcode == 0xED and self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state) == 0x79:
                # OUT (C), A で Cレジスタが A8H の場合
                if self._get_r8(regs, "C") == 0xA8:
                    val_a = self._get_r8(regs, "A")
                    new_sstate = self._compute_out_a8_slot_state(slot_state, val_a)
                    if new_sstate != slot_state:
                        log_key = (pc, "OUT_A8", new_sstate)
                        if log_key not in self.logged_slot_switches:
                            self.logged_slot_switches.add(log_key)
                            self.logger.log(
                                f"[+] スロット切替を実行: PC={format_asm_hex(pc)} 命令=OUT (C), A "
                                f"(出力値 A={format_asm_hex(val_a, 2)}) -> 新スロット状態={new_sstate[1]}"
                            )
                        slot_state = new_sstate
                        self.mem.set_active_slot_state(slot_state)
                        is_normal_rom = (not self.mem.is_megarom and not self.mem.is_com_format)
                        if is_normal_rom and new_sstate[1][PAGE_1] == DEV_ROM:
                            self.mem.default_slot_state = new_sstate

            flags = regs.setdefault("FLAGS", {"Z": None, "CY": None})

            # ---------------------------------------------------------
            # 16ビット即値ロード命令の追跡 (ld rp, nn: 01H, 11H, 21H, 31H)
            # ---------------------------------------------------------
            if imm16 is not None:
                if opcode in [0x01, 0x11, 0x21, 0x31]:
                    rname = {0x01: "BC", 0x11: "DE", 0x21: "HL", 0x31: "SP"}[opcode]
                    self._set_r16(regs, rname, imm16, pc)
                    mem_loads.pop(rname, None)
                    # C000H 以上の RAM ワーク領域アドレスが即値ロードされた場合はワーク変数として登録
                    if imm16 >= 0xC000 and not self.mem.is_rom_address(imm16, bank_state=bank_state, slot_state=slot_state):
                        self.registry.register_address(imm16, is_work=True, bank_state=bank_state)
                elif opcode in [0xDD, 0xFD]:
                    sub_op = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                    if sub_op == 0x21:
                        rname = "IX" if opcode == 0xDD else "IY"
                        self._set_r16(regs, rname, imm16, pc)
                        mem_loads.pop(rname, None)
                        if imm16 >= 0xC000 and not self.mem.is_rom_address(imm16, bank_state=bank_state, slot_state=slot_state):
                            self.registry.register_address(imm16, is_work=True, bank_state=bank_state)

            # ---------------------------------------------------------
            # 8ビット即値ロード命令の追跡 (ld r, n)
            # ---------------------------------------------------------
            if opcode in [0x06, 0x0E, 0x16, 0x1E, 0x26, 0x2E, 0x3E]:
                r_map = {0x06: "B", 0x0E: "C", 0x16: "D", 0x1E: "E", 0x26: "H", 0x2E: "L", 0x3E: "A"}
                n = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                self._set_r8(regs, r_map[opcode], n, pc)

            # ---------------------------------------------------------
            # 8ビットレジスタ間転送命令の追跡 (ld r, r': 40H～7FH、HALT除外)
            # ---------------------------------------------------------
            elif 0x40 <= opcode <= 0x7F and opcode != 0x76:
                d_idx = (opcode >> 3) & 7
                s_idx = opcode & 7
                if d_idx != 6 and s_idx != 6:  # (HL) 間接参照除外
                    d_name = REG8[d_idx].upper()
                    s_name = REG8[s_idx].upper()
                    self._set_r8(regs, d_name, self._get_r8(regs, s_name), regs.get(s_name, {}).get("source_pc"))

            # ---------------------------------------------------------
            # ビット操作命令 (CBプレフィックス: BIT, SET, RES)
            # ---------------------------------------------------------
            elif opcode == 0xCB:
                cb_op = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                bit_num = (cb_op >> 3) & 7
                r_idx = cb_op & 7
                if r_idx != 6:  # 8ビットレジスタ対象
                    r_name = REG8[r_idx].upper()
                    cur_val = self._get_r8(regs, r_name)

                    if 0x40 <= cb_op <= 0x7F:
                        # BIT b, r: 指定ビットをテストして Z フラグに反映
                        bit_val = (cur_val >> bit_num) & 1
                        flags["Z"] = 1 if bit_val == 0 else 0
                    elif 0x80 <= cb_op <= 0xBF:
                        # RES b, r: 指定ビットを 0 にクリア
                        new_val = cur_val & (~(1 << bit_num) & 0xFF)
                        self._set_r8(regs, r_name, new_val, pc)
                    elif 0xC0 <= cb_op <= 0xFF:
                        # SET b, r: 指定ビットを 1 にセット
                        new_val = cur_val | (1 << bit_num)
                        self._set_r8(regs, r_name, new_val, pc)

            # ---------------------------------------------------------
            # 8ビット論理演算・算術演算・ローテート命令
            # ---------------------------------------------------------
            # XOR A (AFH): レジスタAのクリア (A=0, Z=1, CY=0)
            elif opcode == 0xAF:
                self._set_r8(regs, "A", 0, pc)
                flags["Z"] = 1
                flags["CY"] = 0

            # 即値論理演算 (AND n: E6H, OR n: F6H, XOR n: EEH)
            elif opcode in [0xE6, 0xF6, 0xEE]:
                n = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                cur_a = self._get_r8(regs, "A")
                if opcode == 0xE6:   res_a = cur_a & n
                elif opcode == 0xF6: res_a = cur_a | n
                else:                res_a = cur_a ^ n
                self._set_r8(regs, "A", res_a, pc)
                flags["Z"] = 1 if res_a == 0 else 0
                flags["CY"] = 0

            # レジスタ論理演算 (AND r, OR r, XOR r: A0H～BFH)
            elif 0xA0 <= opcode <= 0xBF:
                alu_op = (opcode >> 3) & 7  # 4: AND, 5: XOR, 6: OR
                src_r = REG8[opcode & 7].upper()
                if src_r in regs and alu_op in [4, 5, 6]:
                    cur_a = self._get_r8(regs, "A")
                    r_val = self._get_r8(regs, src_r)
                    if alu_op == 4:   res_a = cur_a & r_val  # AND
                    elif alu_op == 5: res_a = cur_a ^ r_val  # XOR
                    elif alu_op == 6: res_a = cur_a | r_val  # OR
                    self._set_r8(regs, "A", res_a, pc)
                    flags["Z"] = 1 if res_a == 0 else 0
                    flags["CY"] = 0

            # 比較命令 (CP n: FEH)
            elif opcode == 0xFE:
                n = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                cur_a = self._get_r8(regs, "A")
                flags["Z"] = 1 if cur_a == n else 0
                flags["CY"] = 1 if cur_a < n else 0

            # RRCA (0FH): Aレジスタの右循環ローテート
            elif opcode == 0x0F:
                cur_a = self._get_r8(regs, "A")
                res_a = ((cur_a >> 1) | ((cur_a & 1) << 7)) & 0xFF
                self._set_r8(regs, "A", res_a, pc)

            # RLCA (07H): Aレジスタの左循環ローテート
            elif opcode == 0x07:
                cur_a = self._get_r8(regs, "A")
                res_a = (((cur_a << 1) & 0xFF) | (cur_a >> 7)) & 0xFF
                self._set_r8(regs, "A", res_a, pc)

            # RRA (1FH): キャリーを含む右ローテート
            elif opcode == 0x1F:
                cur_a = self._get_r8(regs, "A")
                res_a = (cur_a >> 1) & 0xFF
                self._set_r8(regs, "A", res_a, pc)

            # RLA (17H): キャリーを含む左ローテート
            elif opcode == 0x17:
                cur_a = self._get_r8(regs, "A")
                res_a = (cur_a << 1) & 0xFF
                self._set_r8(regs, "A", res_a, pc)

            # 16ビットレジスタ加算 (ADD HL, rp: 09H, 19H, 29H, 39H)
            elif opcode in [0x09, 0x19, 0x29, 0x39]:
                rp = {0x09: "BC", 0x19: "DE", 0x29: "HL", 0x39: "SP"}[opcode]
                sum_hl = (self._get_r16(regs, "HL") + self._get_r16(regs, rp)) & 0xFFFF
                # テーブル参照 (BASE + OFFSET) の逆引きを可能にするため、
                # 加算前の HL が持っていた即値ロード元 (source_pc, source_val) を保持して引き継ぐ
                orig_src_pc = regs.get("HL", {}).get("source_pc")
                orig_src_val = regs.get("HL", {}).get("source_val")
                self._set_r16(regs, "HL", sum_hl, pc)
                if orig_src_pc is not None and orig_src_val is not None:
                    regs["HL"]["source_pc"] = orig_src_pc
                    regs["HL"]["source_val"] = orig_src_val

            # ---------------------------------------------------------
            # ワークエリア・メモリからのロード追跡 (動的変数としてフラグを未確定化)
            # ---------------------------------------------------------
            if opcode == 0x3A:          # 3AH: ld a, (nn)
                # 動的ワーク変数からのロード: A の値およびフラグを不確定値として扱う
                regs.pop("A", None)
                flags["Z"] = None
                flags["CY"] = None
            elif opcode == 0x2A:        # 2AH: ld hl, (nn)
                mem_loads["HL"] = access_addr
            elif opcode == 0xED:
                sub_op = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                if sub_op == 0x4B:      # ED 4BH: ld bc, (nn)
                    mem_loads["BC"] = access_addr
                elif sub_op == 0x5B:    # ED 5BH: ld de, (nn)
                    mem_loads["DE"] = access_addr
            elif opcode in [0xDD, 0xFD]:
                sub_op = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                if sub_op == 0x2A:      # DD/FD 2AH: ld ix/iy, (nn)
                    rname = "IX" if opcode == 0xDD else "IY"
                    mem_loads[rname] = access_addr

            # ---------------------------------------------------------
            # メモリへの書き込み命令の検出 (WORK属性の決定およびマッパー切替検知)
            # ---------------------------------------------------------
            if access_addr is not None:
                is_write = False
                w_reg = None
                # 32H: ld (nn), a / 22H: ld (nn), hl
                if opcode in [0x32, 0x22]:
                    is_write = True
                    w_reg = "A" if opcode == 0x32 else "HL"
                elif opcode == 0xED:
                    sub_op = self.mem.get_byte(pc + 1)
                    # ED 43H: ld (nn), bc / ED 53H: ld (nn), de / ED 73H: ld (nn), sp
                    if sub_op in [0x43, 0x53, 0x73]:
                        is_write = True
                        w_reg = {0x43: "BC", 0x53: "DE", 0x73: "SP"}[sub_op]
                elif opcode in [0xDD, 0xFD]:
                    sub_op = self.mem.get_byte(pc + 1)
                    # DD/FD 22H: ld (nn), ix / ld (nn), iy
                    if sub_op == 0x22:
                        is_write = True
                        w_reg = "IX" if opcode == 0xDD else "IY"

                if is_write:
                    # 【メガロム対応】マッパーのバンク切り替えアドレスへの書き込み判定
                    # 例: KONAMIマッパーで 6000H, 8000H, A000H への書き込み、ASCII8で 6000H-7FFFH への書き込み
                    if self.mem.is_megarom and self.mem.mapper.is_switch_address(access_addr):
                        # 直前追跡レジスタから切り替え先バンク番号を取得
                        write_val = regs.get(w_reg, {}).get("val") if w_reg in regs else None
                        if write_val is not None:
                            new_bank_state = self.mem.mapper.apply_write(bank_state, access_addr, write_val)
                            if new_bank_state != bank_state:
                                log_key = (pc, access_addr, write_val, new_bank_state)
                                if log_key not in self.logged_bank_switches:
                                    self.logged_bank_switches.add(log_key)
                                    self.logger.log(
                                        f"[+] バンク切替を検出: PC={format_asm_hex(pc)} "
                                        f"アドレス={format_asm_hex(access_addr)} 値={format_asm_hex(write_val, 2)} "
                                        f"-> 新状態={new_bank_state}"
                                    )
                                # 現在の実行コンテキストおよび仮想MMUの状態を新しいバンク状態に更新
                                bank_state = new_bank_state
                                self.mem.set_active_bank_state(bank_state)
                        # マッパー切替アドレス自体はハードウェア制御用レジスタであり、RAM上のWORK変数ではないため
                        # 属性マークは行わず、シンボルレジスタへの登録のみ留める
                        self.registry.register_address(access_addr, size=access_sz, is_work=False, bank_state=bank_state)
                    else:
                        # 通常のメモリ書き込み: 静的DATAではなく動的変数領域(WORK)としてマーク
                        self.mem.mark_attribute(access_addr, "WORK", bank_state=bank_state, slot_state=slot_state)
                        self.mem.discard_attribute(access_addr, "DATA", bank_state=bank_state, slot_state=slot_state)
                        self.registry.register_address(access_addr, size=access_sz, is_work=True, bank_state=bank_state)

                    # MSX 割り込みフック登録の検出 (例: ld (H_TIMI), hl 等)
                    if access_addr in MSX_HOOK_ADDRS and w_reg in regs:
                        h_addr = regs[w_reg]["val"]
                        h_src_pc = regs[w_reg]["source_pc"]
                        if self.mem.is_valid_address(h_addr, bank_state=bank_state, slot_state=slot_state):
                            log_key = (access_addr, h_addr, h_src_pc)
                            if log_key not in self.logged_interrupt_hooks:
                                self.logged_interrupt_hooks.add(log_key)
                                self.logger.log(
                                    f"[+] 割り込みフック登録を検出: {format_asm_hex(access_addr)} <- ハンドラ: "
                                    f"{format_asm_hex(h_addr)} (PC: {format_asm_hex(pc)})"
                                )
                            # フック先ハンドラをコードエントリとして追跡スタックに追加
                            # ハンドラが存在する空間のバンク状態・スロット状態を引き渡す
                            self.registry.register_address(h_addr, is_code=True, bank_state=bank_state)
                            stack.append((h_addr, {
                                "bank_state": bank_state,
                                "slot_state": slot_state,
                                "regs": copy.deepcopy(regs),
                                "mem_loads": copy.deepcopy(mem_loads),
                                "history": list(history)
                            }))

                    # ポインタ保持用ワークエリアへの書き込み検出
                    if access_addr in self.pointer_work_addresses and w_reg in regs:
                        s_pc = regs[w_reg]["source_pc"]
                        s_val = regs[w_reg]["source_val"]
                        if s_pc is not None and self.mem.is_valid_address(s_val, bank_state=bank_state, slot_state=slot_state):
                            self.pointer_load_pcs.add(s_pc)
                            self.registry.register_address(s_val, bank_state=bank_state)
                            log_key = (access_addr, s_val, s_pc)
                            if log_key not in self.logged_pointer_writes:
                                self.logged_pointer_writes.add(log_key)
                                self.logger.log(
                                    f"[+] 間接参照アドレス用WORK代入を検出: WORK: {format_asm_hex(access_addr)} "
                                    f"<- 値: {format_asm_hex(s_val)} (ロード位置: {format_asm_hex(s_pc)})"
                                )
                else:
                    self.registry.register_address(access_addr, size=access_sz, bank_state=bank_state)

            # ---------------------------------------------------------
            # 間接参照ポインタの検出 (HL, DE, BC, IX, IY による間接アクセス)
            # ---------------------------------------------------------
            # (HL) 間接参照:
            # 40H～7FH のうち (HL) 参照命令 (76H HALT 除く)、80H～BFH の (HL) 演算命令、36H: ld (hl), n
            is_ind_hl = (0x40 <= opcode <= 0x7F and (opcode & 7) == 6 and opcode != 0x76) or \
                        (0x80 <= opcode <= 0xBF and (opcode & 7) == 6) or (opcode == 0x36)
            if opcode == 0xCB:
                # CBプレフィックス下位3ビットが 6 の場合: rlc (hl), bit b, (hl) 等
                sub_cb = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                if (sub_cb & 7) == 6:
                    is_ind_hl = True

            # 間接メモリアクセス発生時、現在のバンク・スロット状態における参照先を登録する
            if is_ind_hl:
                self._handle_pointer_dereference("HL", pc, regs, mem_loads, bank_state, slot_state)
            elif opcode in [0x0A, 0x02]: # 0AH: ld a, (bc) / 02H: ld (bc), a
                self._handle_pointer_dereference("BC", pc, regs, mem_loads, bank_state, slot_state)
            elif opcode in [0x1A, 0x12]: # 1AH: ld a, (de) / 12H: ld (de), a
                self._handle_pointer_dereference("DE", pc, regs, mem_loads, bank_state, slot_state)
            elif opcode in [0xDD, 0xFD]:
                sub_op = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                reg_name = "IX" if opcode == 0xDD else "IY"
                is_ind_idx = False
                if sub_op == 0xCB:
                    is_ind_idx = True # DDCB / FDCB は常に (IX+d) / (IY+d) 間接アクセス
                elif sub_op in [0x34, 0x35, 0x36]: # inc/dec/ld (ix+d), n
                    is_ind_idx = True
                elif 0x40 <= sub_op <= 0xBF and sub_op != 0x76:
                    if ((sub_op >> 3) & 7) == 6 or (sub_op & 7) == 6:
                        is_ind_idx = True
                if is_ind_idx:
                    self._handle_pointer_dereference(reg_name, pc, regs, mem_loads, bank_state, slot_state)
            elif opcode == 0xED:
                sub_op = self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state)
                # ブロック転送命令による HL(転送元) / DE(転送先) の間接参照
                # A0H: LDI, B0H: LDIR, A8H: LDD, B8H: LDDR
                if sub_op in [0xA0, 0xB0, 0xA8, 0xB8]:
                    self._handle_pointer_dereference("HL", pc, regs, mem_loads, bank_state, slot_state)
                    self._handle_pointer_dereference("DE", pc, regs, mem_loads, bank_state, slot_state)

            # ---------------------------------------------------------
            # システムコール引数の検出 (RST 30H または CALL BIOS/BDOS)
            # ---------------------------------------------------------
            if opcode == 0xF7:  # RST 30H (MSX CALSLT: インタースロットコール)
                target_sys = self.mem.get_word(pc + 2, bank_state=bank_state, slot_state=slot_state)
                self._check_system_args(target_sys, regs, bank_state=bank_state, slot_state=slot_state)

            for tgt in branch_targets:
                self._check_system_args(tgt, regs, bank_state=bank_state, slot_state=slot_state)
                self.registry.register_address(tgt, is_code=True, bank_state=bank_state)

            # ---------------------------------------------------------
            # 条件分岐のフラグ評価 (JR cc, JP cc, CALL cc)
            # ---------------------------------------------------------
            cond_name = None
            is_conditional_jump = False

            # JR cc (20H: NZ, 28H: Z, 30H: NC, 38H: C)
            if opcode in [0x20, 0x28, 0x30, 0x38]:
                cond_name = {0x20: "nz", 0x28: "z", 0x30: "nc", 0x38: "c"}[opcode]
                is_conditional_jump = True
            # JP cc (C2H: NZ, CAH: Z, D2H: NC, DAH: C)
            elif opcode in [0xC2, 0xCA, 0xD2, 0xDA]:
                cond_name = {0xC2: "nz", 0xCA: "z", 0xD2: "nc", 0xDA: "c"}[opcode]
                is_conditional_jump = True
            # CALL cc (C4H: NZ, CCH: Z, D4H: NC, DCH: C)
            elif opcode in [0xC4, 0xCC, 0xD4, 0xDC]:
                cond_name = {0xC4: "nz", 0xCC: "z", 0xD4: "nc", 0xDC: "c"}[opcode]

            cond_result = self._eval_condition(cond_name, flags) if cond_name else None

            # 条件分岐の処理: 静的コード解析の大原則に従い、
            # 条件付き分岐 (JR cc, JP cc, CALL cc) では成立パス (分岐先) と
            # 非成立パス (フォールスルー) の双方を無条件に探索キューへ追加する。
            # 重複する経路は state_key による訪問済み検査で自然に枝刈りされる。
            for tgt in branch_targets:
                self._check_system_args(tgt, regs, bank_state=bank_state)
                self.registry.register_address(tgt, is_code=True, bank_state=bank_state)
                if self.mem.is_valid_address(tgt, bank_state=bank_state, slot_state=slot_state):
                    stack.append((tgt, {
                        "bank_state": bank_state,
                        "slot_state": slot_state,
                        "regs": copy.deepcopy(regs),
                        "mem_loads": copy.deepcopy(mem_loads),
                        "history": list(history)
                    }))

            # ---------------------------------------------------------
            # ジャンプテーブルの検出と追跡
            # ---------------------------------------------------------
            # E9H: jp (hl)
            if opcode == 0xE9:
                self._detect_and_expand_jump_table("HL", history, stack, regs, mem_loads, bank_state=bank_state, slot_state=slot_state)
            # DD E9H: jp (ix) / FD E9H: jp (iy)
            elif opcode in [0xDD, 0xFD] and self.mem.get_byte(pc + 1, bank_state=bank_state, slot_state=slot_state) == 0xE9:
                target_reg = "IX" if opcode == 0xDD else "IY"
                self._detect_and_expand_jump_table(target_reg, history, stack, regs, mem_loads, bank_state=bank_state, slot_state=slot_state)

            # 連続するJPテーブル (C3H xx xx が直後に連続して配置されている領域) の追跡
            if opcode == 0xC3:
                next_pc = pc + 3
                if self.mem.is_valid_address(next_pc, bank_state=bank_state, slot_state=slot_state) and self.mem.get_byte(next_pc, bank_state=bank_state, slot_state=slot_state) == 0xC3:
                    stack.append((next_pc, {
                        "bank_state": bank_state,
                        "slot_state": slot_state,
                        "regs": copy.deepcopy(regs),
                        "mem_loads": copy.deepcopy(mem_loads),
                        "history": list(history)
                    }))

            # 現在の実行経路の命令履歴を更新 (直近12命令分を保持)
            history.append((pc, opcode, imm16))
            if len(history) > 12:
                history.pop(0)

            # フォールスルー (無条件ジャンプ・無条件復帰などの終端命令以外は常に後続命令をスタックに追加)
            if not is_terminal:
                stack.append((pc + length, {
                    "bank_state": bank_state,
                    "slot_state": slot_state,
                    "regs": copy.deepcopy(regs),
                    "mem_loads": copy.deepcopy(mem_loads),
                    "history": list(history)
                }))

    def _get_r8(self, regs, r_name):
        """8ビットレジスタの値 (0～255) を取得する。"""
        r = r_name.upper()
        return regs.get(r, {}).get("val", 0) & 0xFF

    def _set_r8(self, regs, r_name, val, pc=None):
        """8ビットレジスタに値を設定する。"""
        r = r_name.upper()
        v = val & 0xFF
        src_pc = pc if pc is not None else regs.get(r, {}).get("source_pc")
        regs[r] = {"val": v, "source_pc": src_pc, "source_val": v}

    def _get_r16(self, regs, rp_name):
        """16ビットレジスタペア (BC, DE, HL, IX, IY, SP) の値を取得する。"""
        rp = rp_name.upper()
        if rp == "BC": return (self._get_r8(regs, "B") << 8) | self._get_r8(regs, "C")
        if rp == "DE": return (self._get_r8(regs, "D") << 8) | self._get_r8(regs, "E")
        if rp == "HL": return (self._get_r8(regs, "H") << 8) | self._get_r8(regs, "L")
        return regs.get(rp, {}).get("val", 0) & 0xFFFF

    def _set_r16(self, regs, rp_name, val, pc=None):
        """16ビットレジスタペアに値を設定する (下位8ビットレジスタも同期更新)。"""
        rp = rp_name.upper()
        v = val & 0xFFFF
        src_pc = pc if pc is not None else regs.get(rp, {}).get("source_pc")
        regs[rp] = {"val": v, "source_pc": src_pc, "source_val": v}
        if rp == "BC":
            self._set_r8(regs, "B", (v >> 8) & 0xFF, pc)
            self._set_r8(regs, "C", v & 0xFF, pc)
        elif rp == "DE":
            self._set_r8(regs, "D", (v >> 8) & 0xFF, pc)
            self._set_r8(regs, "E", v & 0xFF, pc)
        elif rp == "HL":
            self._set_r8(regs, "H", (v >> 8) & 0xFF, pc)
            self._set_r8(regs, "L", v & 0xFF, pc)

    def _eval_condition(self, cond_str, flags):
        """条件コード (NZ, Z, NC, C) を現在のフラグ状態 (Z, CY) に照らして評価する。

        戻り値:
            bool or None: 成立なら True, 不成立なら False, フラグ未確定なら None
        """
        c = cond_str.lower()
        z = flags.get("Z")
        cy = flags.get("CY")
        if c == "nz": return (not z) if z is not None else None
        if c == "z":  return bool(z) if z is not None else None
        if c == "nc": return (not cy) if cy is not None else None
        if c == "c":  return bool(cy) if cy is not None else None
        return True

    def _compute_out_a8_slot_state(self, current_slot_state, val_a8):
        """PPI Port A (ポート A8H: 基本スロット選択レジスタ) への出力値から新スロット状態を算出する。

        引数:
            current_slot_state (tuple): 現在の ((slots...), (devs...)) スロット状態
            val_a8 (int): ポート A8H に出力された 8ビット値

        戻り値:
            tuple: ((new_slots...), (new_devs...)) 更新後のスロット状態タプル
        """
        # 各ページの選択スロット番号 (0～3) を抽出
        p0_slot = (val_a8 >> 0) & 3
        p1_slot = (val_a8 >> 2) & 3
        p2_slot = (val_a8 >> 4) & 3
        p3_slot = (val_a8 >> 6) & 3

        new_slots = (p0_slot, p1_slot, p2_slot, p3_slot)
        new_devs = [DEV_NONE, DEV_NONE, DEV_NONE, DEV_NONE]

        # カートリッジが挿入されているスロット番号 (スロット1)
        cart_slot = SLOT_CART

        # Page 0 (0000H～3FFFH): スロット0なら MAIN ROM (BIOS)、カートリッジならROM、それ以外はRAM
        if p0_slot == SLOT_MAIN_ROM:
            new_devs[PAGE_0] = DEV_BIOS
        elif p0_slot == cart_slot:
            new_devs[PAGE_0] = DEV_ROM
        else:
            new_devs[PAGE_0] = DEV_RAM

        # Page 1 (4000H～7FFFH): スロット0なら MAIN ROM (BASIC)、カートリッジならROM、それ以外はRAM
        if p1_slot == SLOT_MAIN_ROM:
            new_devs[PAGE_1] = DEV_BASIC
        elif p1_slot == cart_slot:
            new_devs[PAGE_1] = DEV_ROM
        else:
            new_devs[PAGE_1] = DEV_RAM

        # Page 2 (8000H～BFFFH): カートリッジスロットならROM、それ以外はメインRAM (ワークエリア)
        if p2_slot == cart_slot:
            new_devs[PAGE_2] = DEV_ROM
        else:
            new_devs[PAGE_2] = DEV_RAM

        # Page 3 (C000H～FFFFH): 通常メインRAM
        if p3_slot == cart_slot:
            new_devs[PAGE_3] = DEV_ROM
        else:
            new_devs[PAGE_3] = DEV_RAM

        return (new_slots, tuple(new_devs))

    def _compute_enaslt_slot_state(self, current_slot_state, slot_id, target_addr):
        """MSX BIOS ENASLT (0024H: スロット切り替えルーチン) の引数から新スロット状態を算出する。

        引数:
            current_slot_state (tuple): 現在のスロット状態
            slot_id (int): AレジスタのスロットID (0～3: 基本スロット, 80H～: 拡張スロット)
            target_addr (int): HLレジスタの対象メモリアドレス

        戻り値:
            tuple: 更新後のスロット状態タプル
        """
        page = (target_addr >> 14) & 3
        pri_slot = slot_id & 3
        cart_slot = 1 if current_slot_state[PAGE_1] == DEV_ROM else 2

        new_pages = list(current_slot_state)

        if page == PAGE_0:
            new_pages[PAGE_0] = DEV_BIOS if pri_slot == 0 else (DEV_ROM if pri_slot == cart_slot else DEV_RAM)
        elif page == PAGE_1:
            new_pages[PAGE_1] = DEV_ROM if pri_slot == cart_slot else DEV_RAM
        elif page == PAGE_2:
            # Page 2 のスロット切り替え: カートリッジROMかRAMワークかを選択
            new_pages[PAGE_2] = DEV_ROM if pri_slot == cart_slot else DEV_RAM
        elif page == PAGE_3:
            new_pages[PAGE_3] = DEV_RAM

        return tuple(new_pages)

    def _handle_pointer_dereference(self, reg_name, pc, regs, mem_loads, bank_state=None, slot_state=None):
        """レジスタ間接参照命令の発生時に、ポインタの参照先および元変数を登録する。

        引数:
            reg_name (str): 間接参照を行っているレジスタ名 ("HL", "DE", "BC", "IX", "IY")
            pc (int): 間接参照命令の実行アドレス
            regs (dict): 現在のレジスタ追跡辞書
            mem_loads (dict): メモリからのロード履歴辞書
            bank_state (tuple, optional): 現在のバンク状態 (メガロム時の物理オフセット解決用)
        """
        if reg_name in mem_loads:
            w_addr = mem_loads[reg_name]
            if w_addr not in self.pointer_work_addresses:
                self.pointer_work_addresses.add(w_addr)
                if w_addr not in self.logged_pointer_works:
                    self.logged_pointer_works.add(w_addr)
                    self.logger.log(f"[*] アドレス格納用WORKを検出: [{format_asm_hex(w_addr)}] (reg: {reg_name}, PC: {format_asm_hex(pc)})")

        reg_info = regs.get(reg_name)
        if reg_info and reg_info["source_pc"] is not None:
            src_pc = reg_info["source_pc"]
            ptr_val = reg_info["val"]
            self.pointer_load_pcs.add(src_pc)
            # バイナリ内、またはRAM領域 (C000H以上) ならシンボル登録を行う
            # メガロム時は bank_state を渡すことで、どのバンクのデータかを特定して登録する
            if self.mem.is_valid_address(ptr_val, bank_state=bank_state) or ptr_val >= 0xC000:
                is_work = (ptr_val >= 0xC000)
                self.registry.register_address(ptr_val, size=1, is_work=is_work, bank_state=bank_state)

    def _check_system_args(self, target_addr, regs, bank_state=None, slot_state=None):
        """呼び出される BIOS / BDOS エントリの引数レジスタに渡されたポインタを登録する。

        引数:
            target_addr (int): 呼び出し先システムエントリのアドレス
            regs (dict): 現在のレジスタ追跡辞書
            bank_state (tuple, optional): 現在のバンク状態 (メガロム時の物理オフセット解決用)
        """
        # MSX BIOS コールの引数ポインタ判定
        if target_addr in BIOS_MEM_ARGS:
            for rname, access_mode, size_spec in BIOS_MEM_ARGS[target_addr]:
                if regs.get(rname) and regs[rname]["source_pc"] is not None:
                    arg_addr = regs[rname]["val"]
                    src_pc = regs[rname]["source_pc"]

                    # バッファ長指定の解決 (指定レジスタの追跡値、固定バイト長、または未指定0)
                    if isinstance(size_spec, str) and size_spec in regs:
                        resolved_sz = regs[size_spec].get("val", 0)
                    elif isinstance(size_spec, int):
                        resolved_sz = size_spec
                    else:
                        resolved_sz = 0

                    is_write = access_mode in [ACCESS_WRITE, ACCESS_RW]

                    # バイナリ内アドレス、またはRAM領域 (C000H以上) の場合に追跡対象とする
                    if self.mem.is_valid_address(arg_addr, bank_state=bank_state) or arg_addr >= 0xC000:
                        log_key = (target_addr, rname, arg_addr)
                        if log_key not in self.logged_sys_args:
                            self.logged_sys_args.add(log_key)
                            mode_str = {ACCESS_READ: "READ", ACCESS_WRITE: "WRITE", ACCESS_RW: "RW"}.get(access_mode, "UNKNOWN")
                            sz_cmt = f", 長さ: {resolved_sz} バイト" if resolved_sz > 0 else ""
                            self.logger.log(
                                f"[+] システム引数参照を検出: {format_asm_hex(target_addr)} 用 "
                                f"{rname}={format_asm_hex(arg_addr)} ({mode_str}{sz_cmt})"
                            )

                        self.pointer_load_pcs.add(src_pc)

                        if self.mem.is_valid_address(arg_addr, bank_state=bank_state):
                            if is_write:
                                # 書き込み先バッファ領域全体を WORK 属性としてマーク (静的 DATA 属性から除外)
                                buf_len = resolved_sz if resolved_sz > 0 else 1
                                for offset in range(buf_len):
                                    target_byte = arg_addr + offset
                                    if self.mem.is_valid_address(target_byte, bank_state=bank_state):
                                        self.mem.mark_attribute(target_byte, "WORK", bank_state=bank_state)
                                        self.mem.discard_attribute(target_byte, "DATA", bank_state=bank_state)
                                self.registry.register_address(arg_addr, size=resolved_sz, is_work=True, bank_state=bank_state)
                            else:
                                # 読み出しデータ領域 (静的 DATA 属性を維持)
                                self.registry.register_address(arg_addr, size=resolved_sz, is_work=False, bank_state=bank_state)
                        else:
                            # バイナリ外の RAM ワークエリア (C000H以上)
                            self.registry.register_address(arg_addr, size=resolved_sz, is_work=True, bank_state=bank_state)

        # MSX-DOS BDOS コールの引数ポインタ判定
        elif target_addr in BDOS_ENTRY_ADDRS:
            fn_code = regs.get("C", {}).get("val")
            if fn_code in BDOS_ARG_REGS:
                for rname, access_mode, size_spec in BDOS_ARG_REGS[fn_code]:
                    if regs.get(rname) and regs[rname]["source_pc"] is not None:
                        arg_addr = regs[rname]["val"]
                        src_pc = regs[rname]["source_pc"]

                        # バッファ長指定の解決 (指定レジスタの追跡値、固定バイト長、または未指定0)
                        if isinstance(size_spec, str) and size_spec in regs:
                            resolved_sz = regs[size_spec].get("val", 0)
                        elif isinstance(size_spec, int):
                            resolved_sz = size_spec
                        else:
                            resolved_sz = 0

                        is_write = access_mode in [ACCESS_WRITE, ACCESS_RW]

                        # バイナリ内アドレス、またはRAM領域 (C000H以上) の場合に追跡対象とする
                        if self.mem.is_valid_address(arg_addr, bank_state=bank_state) or arg_addr >= 0xC000:
                            log_key = (target_addr, fn_code, rname, arg_addr)
                            if log_key not in self.logged_sys_args:
                                self.logged_sys_args.add(log_key)
                                mode_str = {ACCESS_READ: "READ", ACCESS_WRITE: "WRITE", ACCESS_RW: "RW"}.get(access_mode, "UNKNOWN")
                                sz_cmt = f", 長さ: {resolved_sz} バイト" if resolved_sz > 0 else ""
                                self.logger.log(
                                    f"[+] BDOS Fn {format_asm_hex(fn_code, 2)} 引数参照を検出: "
                                    f"{rname}={format_asm_hex(arg_addr)} ({mode_str}{sz_cmt})"
                                )

                            self.pointer_load_pcs.add(src_pc)

                            if self.mem.is_valid_address(arg_addr, bank_state=bank_state):
                                if is_write:
                                    # 書き込み先バッファ・FCB領域全体を WORK 属性としてマーク (静的 DATA 属性から除外)
                                    buf_len = resolved_sz if resolved_sz > 0 else 1
                                    for offset in range(buf_len):
                                        target_byte = arg_addr + offset
                                        if self.mem.is_valid_address(target_byte, bank_state=bank_state):
                                            self.mem.mark_attribute(target_byte, "WORK", bank_state=bank_state)
                                            self.mem.discard_attribute(target_byte, "DATA", bank_state=bank_state)
                                    self.registry.register_address(arg_addr, size=resolved_sz, is_work=True, bank_state=bank_state)
                                else:
                                    # 読み出しデータ領域 (静的 DATA 属性を維持)
                                    self.registry.register_address(arg_addr, size=resolved_sz, is_work=False, bank_state=bank_state)
                        else:
                            # バイナリ外の RAM ワークエリア (C000H以上)
                            self.registry.register_address(arg_addr, size=resolved_sz, is_work=True, bank_state=bank_state)

    def _detect_and_expand_jump_table(self, target_reg, history, stack, regs, mem_loads, bank_state=None, slot_state=None):
        """JP (HL) / JP (IX) パターンからジャンプテーブルのベースアドレスを特定し分岐先を回収する。

        【不具合修正・ロジック強化】
        直前の実行履歴 (同一経路のみ) からベースアドレス候補を探索し、
        さらにテーブル参照イディオムの妥当性を検証した上で安全に分岐先を展開する。

        引数:
            target_reg (str): ジャンプに使用されたレジスタ ("HL", "IX", "IY")
            history (list): その実行経路で直前に実行された命令履歴
            stack (list): 解析待ちスタック
            regs (dict): レジスタ状態辞書
            mem_loads (dict): メモリロード状態辞書
            bank_state (tuple, optional): 現在のバンク状態
            slot_state (tuple, optional): 現在のスロット状態 (回収した分岐先へ引き渡す)
        """
        table_base = None
        has_table_calc = False

        # 直前の履歴を逆順に走査し、テーブルベースロードとポインタ計算のイディオムを照合
        for h_pc, h_op, h_imm in reversed(history):
            # 29H: add hl, hl / 09H: add hl, bc / 19H: add hl, de などのテーブル加算
            if target_reg == "HL" and h_op in [0x09, 0x19, 0x29]:
                has_table_calc = True
            elif target_reg in ["IX", "IY"] and h_op in [0x09, 0x19]:
                has_table_calc = True

            # テーブルベースアドレスのロード命令を特定
            if target_reg == "HL" and h_op == 0x21 and h_imm is not None:  # 21H: ld hl, nn
                table_base = h_imm
                break
            elif target_reg == "IX" and h_op == 0xDD and h_imm is not None:  # DD 21H: ld ix, nn
                table_base = h_imm
                break
            elif target_reg == "IY" and h_op == 0xFD and h_imm is not None:  # FD 21H: ld iy, nn
                table_base = h_imm
                break

        if table_base is None or not self.mem.is_valid_address(table_base, bank_state=bank_state, slot_state=slot_state):
            return

        self.registry.register_address(table_base, bank_state=bank_state)
        cur_ptr = table_base
        invalid_consecutive = 0
        collected_targets = []

        # テーブルから2バイト単位 (リトルエンディアン) でターゲットアドレスを走査
        while self.mem.is_valid_address(cur_ptr, bank_state=bank_state, slot_state=slot_state):
            if cur_ptr > table_base:
                # 既に別ラベルが定義されている、あるいは確定済みCODE領域に衝突した場合は終了
                if cur_ptr in self.registry.labels:
                    break
                if self.mem.has_attribute(cur_ptr, "CODE", bank_state=bank_state, slot_state=slot_state):
                    break

            # 1つのテーブルの走査上限は安全のため 512 バイト (256エントリ) とする
            if (cur_ptr - table_base) >= 512:
                break

            tgt_addr = self.mem.get_word(cur_ptr, bank_state=bank_state, slot_state=slot_state)
            # アドレスの妥当性検証 (バイナリ範囲内かつ 0000H, FFFFH でないこと)
            is_valid = self.mem.is_valid_address(tgt_addr, bank_state=bank_state, slot_state=slot_state) and tgt_addr not in [0x0000, 0xFFFF]

            if is_valid:
                invalid_consecutive = 0
                self.registry.register_address(tgt_addr, is_code=True, bank_state=bank_state)
                # テーブルから得られた分岐先へ現在のバンク状態・スロット状態を引き渡してスタックへ積む
                stack.append((tgt_addr, {
                    "bank_state": bank_state,
                    "slot_state": slot_state,
                    "regs": copy.deepcopy(regs),
                    "mem_loads": copy.deepcopy(mem_loads),
                    "history": list(history)
                }))
                collected_targets.append(tgt_addr)
            else:
                invalid_consecutive += 1
                # 無効なアドレスが2ワード連続した時点でテーブル終端と判定
                if invalid_consecutive >= 2:
                    break
            cur_ptr += 2

        if collected_targets and table_base not in self.logged_jump_tables:
            self.logged_jump_tables.add(table_base)
            tbl_end = cur_ptr - 1
            min_tgt = min(collected_targets)
            max_tgt = max(collected_targets)
            self.logger.log(
                f"[+] ジャンプテーブルを自動検出: {format_asm_hex(table_base)} - {format_asm_hex(tbl_end)} "
                f"({len(collected_targets)} エントリ)"
            )
            self.logger.log(
                f"    - 分岐先範囲: {format_asm_hex(min_tgt)} - {format_asm_hex(max_tgt)}"
            )

    def run_gap_sweep(self):
        """CODE属性の間に挟まれた未参照ブロック (間接コール等で通常の追跡から漏れたルーチン) を検出し、追加解析を行う。
        メガロム時は物理ROMの全バンクを対象に走査を行い、各バンクのコンテキストでエントリを回収する。
        """
        new_entries = []

        if self.mem.is_megarom:
            # ---------------------------------------------------------
            # メガロム時のギャップ走査: 全物理バンクを走査
            # ---------------------------------------------------------
            bank_size = self.mem.mapper.BANK_SIZE
            num_banks = self.mem.mapper.num_banks
            referenced_phys = set(self.registry.phys_labels.keys())

            for bank_idx in range(num_banks):
                bank_phys_start = bank_idx * bank_size
                bank_phys_end = bank_phys_start + bank_size
                window_base = self.mem.mapper.get_default_window_base(bank_idx)

                # 該当バンク用の仮想MMU状態を構築
                # ASCII16 (要素数2) の場合は 8000H を窓1として扱い、8KBマッパーでは窓2として扱う
                test_state = list(self.mem.mapper.get_initial_bank_state())
                if len(test_state) == 2:
                    w_idx = 0 if window_base == 0x4000 else 1
                else:
                    w_idx = 0 if window_base == 0x4000 else (1 if window_base == 0x6000 else 2)

                if w_idx < len(test_state):
                    test_state[w_idx] = bank_idx
                bank_state = tuple(test_state)

                in_gap = False
                gap_start_phys = None

                for phys in range(bank_phys_start, bank_phys_end):
                    is_code = self.mem.has_attribute_phys(phys, "CODE")
                    is_work = self.mem.has_attribute_phys(phys, "WORK")

                    if not is_code and not is_work:
                        if not in_gap:
                            if phys > bank_phys_start and self.mem.has_attribute_phys(phys - 1, "CODE"):
                                in_gap = True
                                gap_start_phys = phys
                    else:
                        if in_gap:
                            gap_end_phys = phys - 1
                            if is_code and gap_end_phys >= gap_start_phys:
                                has_ref = any(p in referenced_phys for p in range(gap_start_phys, gap_end_phys + 1))
                                if not has_ref:
                                    first_b = self.mem.get_byte_phys(gap_start_phys)
                                    # パディングバイト (00H または FFH) の連続でなければ未参照コードエントリとして回収
                                    if first_b not in [0x00, 0xFF]:
                                        gap_offset = gap_start_phys - bank_phys_start
                                        gap_pc = window_base + gap_offset
                                        self.logger.log(
                                            f"[*] 未参照コードブロックを検出: バンク{bank_idx:02X} "
                                            f"{format_asm_hex(gap_pc)} (物理: {format_asm_hex(gap_start_phys, 5)})"
                                        )
                                        self.registry.register_address(gap_pc, is_code=True, bank_state=bank_state, phys_addr=gap_start_phys)
                                        self.registry.phys_uncalled_entries.add(gap_start_phys)
                                        new_entries.append((gap_pc, bank_state))
                            in_gap = False
        else:
            # ---------------------------------------------------------
            # 通常ROM / COM / BLOAD 時のギャップ走査: フラットな16ビット空間を走査
            # ---------------------------------------------------------
            in_gap = False
            gap_start = None
            referenced = set(self.registry.labels.keys())

            # 通常カートリッジROMの場合、Page 1 と Page 2 の双方が DEV_ROM である
            # 実行時スロット状態を確実に走査コンテキストとして適用する
            is_normal_rom = (not self.mem.is_megarom and not self.mem.is_com_format)
            if is_normal_rom and self.mem.base_addr >= 0x4000:
                active_sstate = (
                    (SLOT_MAIN_ROM, SLOT_CART, SLOT_CART, SLOT_MAIN_RAM),
                    (DEV_BIOS, DEV_ROM, DEV_ROM, DEV_RAM)
                )
            else:
                active_sstate = self.mem.current_slot_state

            for addr in range(self.mem.base_addr, self.mem.end_addr):
                is_code = self.mem.has_attribute(addr, "CODE", slot_state=active_sstate)
                is_work = self.mem.has_attribute(addr, "WORK", slot_state=active_sstate)

                if not is_code and not is_work:
                    # 直前がCODEで現在地がDATA (未確定) の場合、ギャップの開始とみなす
                    if not in_gap:
                        if addr > self.mem.base_addr and self.mem.has_attribute(addr - 1, "CODE", slot_state=active_sstate):
                            in_gap = True
                            gap_start = addr
                else:
                    if in_gap:
                        gap_end = addr - 1
                        # ギャップの終端が再びCODEに接続しており、かつ内部に既存ラベル参照が存在しない場合
                        if is_code and gap_end >= gap_start:
                            has_ref = any(a in referenced for a in range(gap_start, gap_end + 1))
                            if not has_ref:
                                first_b = self.mem.get_byte(gap_start, slot_state=active_sstate)
                                # パディング (00H や FFH の連続) でなければ未呼び出しコードエントリとして回収
                                if first_b not in [0x00, 0xFF]:
                                    self.logger.log(f"[*] 未参照コードブロックを検出: {format_asm_hex(gap_start)} - {format_asm_hex(gap_end)}")
                                    self.registry.register_address(gap_start, is_code=True)
                                    self.registry.uncalled_entries.add(gap_start)
                                    # 回収したルーチンへ確実に ROM 有効化スロット状態を引き渡す
                                    new_entries.append((gap_start, None, active_sstate))
                        in_gap = False

        # 発見した未参照ブロックの先頭から再度フロー解析を実行
        # 回収した各ルーチンが属する固有のバンク・スロット状態を引き渡して再解析する
        if new_entries:
            self._trace_from_entries(new_entries)

    def merge_unreferenced_work_data(self):
        """WORK変数の直後に存在する未参照の短いDATA領域をMERGE属性として統合する。

        バイナリ内でワークエリアや変数の直後に存在する1～2バイトの余白 (パディングや
        複数バイト変数の後続バイト) が孤立した db として出力されるのを抑制する。
        メガロム時は物理ROM全容量にわたって属性を走査・統合する。
        """
        if self.max_merge_limit < 1:
            return

        if self.mem.is_megarom:
            # メガロム時: 物理ROMオフセット全体を走査
            total_phys = len(self.mem.raw_bytes)
            for phys in range(total_phys):
                if self.mem.has_attribute_phys(phys, "WORK"):
                    next_phys = phys + 1
                    merge_count = 0
                    while next_phys < total_phys:
                        # 物理ラベルが定義されているか、別のWORK領域に到達した場合は中断
                        if next_phys in self.registry.phys_labels or self.mem.has_attribute_phys(next_phys, "WORK"):
                            break
                        if merge_count >= self.max_merge_limit:
                            break
                        if (self.mem.has_attribute_phys(next_phys, "DATA") and
                                not self.mem.has_attribute_phys(next_phys, "CODE") and
                                not self.mem.has_attribute_phys(next_phys, "WORK")):
                            self.mem.mark_attribute_phys(next_phys, "MERGE")
                            self.mem.discard_attribute_phys(next_phys, "DATA")
                            merge_count += 1
                            next_phys += 1
                        else:
                            break
        else:
            # 通常ROM / COM / BLOAD 時: フラットな16ビット空間を走査
            for addr in range(self.mem.base_addr, self.mem.end_addr):
                if self.mem.has_attribute(addr, "WORK"):
                    next_addr = addr + 1
                    merge_count = 0
                    while next_addr < self.mem.end_addr:
                        if next_addr in self.registry.labels or self.mem.has_attribute(next_addr, "WORK"):
                            break
                        if merge_count >= self.max_merge_limit:
                            break
                        if (self.mem.has_attribute(next_addr, "DATA") and
                                not self.mem.has_attribute(next_addr, "CODE") and
                                not self.mem.has_attribute(next_addr, "WORK")):
                            self.mem.mark_attribute(next_addr, "MERGE")
                            self.mem.discard_attribute(next_addr, "DATA")
                            merge_count += 1
                            next_addr += 1
                        else:
                            break


# =====================================================================
# メガロムマッパー定義クラス群 (仮想MMUレイヤ)
# =====================================================================
class MegaRomMapper:
    """メガロムマッパーの抽象基底クラス。

    各マッパー方式における論理ウィンドウ分割、バンク切替アドレス判定、
    および論理アドレスからROM物理オフセットへの変換を規定する。
    """
    NAME = "UNKNOWN"
    BANK_SIZE = 0x2000  # 標準バンクサイズ (8KB)

    def __init__(self, rom_size):
        self.rom_size = rom_size
        self.num_banks = max(1, rom_size // self.BANK_SIZE)

    def get_initial_bank_state(self):
        """起動時の初期バンク割り当てタプルを返す。"""
        raise NotImplementedError

    def is_switch_address(self, addr):
        """指定アドレスへの書き込みがバンク切り替えを引き起こすか判定する。"""
        raise NotImplementedError

    def apply_write(self, current_state, addr, val):
        """書き込みアドレスと値から新しいバンク状態タプルを返す。"""
        raise NotImplementedError

    def to_phys_offset(self, bank_state, logical_addr):
        """現在のバンク状態に基づき論理アドレス(16bit)をROM物理オフセットに変換する。
        ROM領域外 (RAMや未マップ領域) の場合は None を返す。
        """
        raise NotImplementedError

    def get_default_window_base(self, bank_idx):
        """指定バンクがソースコード出力時に通常配置されるべきデフォルト論理ベースアドレス (ORG) を返す。
        派生クラスでオーバーライドされない場合は 8000H (MSXの標準可変バンク窓) を返す。
        """
        return 0x8000


class KonamiMapper(MegaRomMapper):
    """コナミ標準マッパー (SCCなし: 8KB*4バンク構成)。

    - 4000H-5FFFH: バンク0固定 (INITヘッダ・常駐共通コード)
    - 6000H-7FFFH: 6000H書き込みで切替 (初期状態はバンク1)
    - 8000H-9FFFH: 8000H書き込みで切替 (メイン可変バンク窓)
    - A000H-BFFFH: A000H書き込みで切替
    """
    NAME = "KONAMI"
    BANK_SIZE = 0x2000

    def get_initial_bank_state(self):
        # リセット直後: ウィンドウ0=0, ウィンドウ1=1, ウィンドウ2=0, ウィンドウ3=0
        return (0, 1, 0, 0)

    def is_switch_address(self, addr):
        return 0x6000 <= addr <= 0xBFFF

    def apply_write(self, current_state, addr, val):
        w0, w1, w2, w3 = current_state
        bank = val & (self.num_banks - 1)
        if 0x6000 <= addr <= 0x7FFF:
            return (w0, bank, w2, w3)
        elif 0x8000 <= addr <= 0x9FFF:
            return (w0, w1, bank, w3)
        elif 0xA000 <= addr <= 0xBFFF:
            return (w0, w1, w2, bank)
        return current_state

    def to_phys_offset(self, bank_state, logical_addr):
        if 0x4000 <= logical_addr < 0x6000:
            return 0 * self.BANK_SIZE + (logical_addr - 0x4000)  # バンク0固定
        elif 0x6000 <= logical_addr < 0x8000:
            return bank_state[1] * self.BANK_SIZE + (logical_addr - 0x6000)
        elif 0x8000 <= logical_addr < 0xA000:
            return bank_state[2] * self.BANK_SIZE + (logical_addr - 0x8000)
        elif 0xA000 <= logical_addr < 0xC000:
            return bank_state[3] * self.BANK_SIZE + (logical_addr - 0xA000)
        return None

    def get_default_window_base(self, bank_idx):
        # バンク0は4000H固定、バンク1は初期配置の6000H、それ以降は切り替え窓2の8000Hに配置
        if bank_idx == 0:
            return 0x4000
        elif bank_idx == 1:
            return 0x6000
        else:
            return 0x8000


class Ascii8Mapper(MegaRomMapper):
    """ASCII 8KBマッパー (8KB*4バンク構成)。

    - 4000H-5FFFH: 6000H-67FFH 書き込みで切替 (窓0)
    - 6000H-7FFFH: 6800H-6FFFH 書き込みで切替 (窓1)
    - 8000H-9FFFH: 7000H-77FFH 書き込みで切替 (窓2)
    - A000H-BFFFH: 7800H-7FFFH 書き込みで切替 (窓3)
    """
    NAME = "ASCII8"
    BANK_SIZE = 0x2000

    def get_initial_bank_state(self):
        # リセット直後は全窓バンク0
        return (0, 0, 0, 0)

    def is_switch_address(self, addr):
        return 0x6000 <= addr <= 0x7FFF

    def apply_write(self, current_state, addr, val):
        w0, w1, w2, w3 = current_state
        bank = val & (self.num_banks - 1)
        if 0x6000 <= addr <= 0x67FF:
            return (bank, w1, w2, w3)
        elif 0x6800 <= addr <= 0x6FFF:
            return (w0, bank, w2, w3)
        elif 0x7000 <= addr <= 0x77FF:
            return (w0, w1, bank, w3)
        elif 0x7800 <= addr <= 0x7FFF:
            return (w0, w1, w2, bank)
        return current_state

    def to_phys_offset(self, bank_state, logical_addr):
        if 0x4000 <= logical_addr < 0x6000:
            return bank_state[0] * self.BANK_SIZE + (logical_addr - 0x4000)
        elif 0x6000 <= logical_addr < 0x8000:
            return bank_state[1] * self.BANK_SIZE + (logical_addr - 0x6000)
        elif 0x8000 <= logical_addr < 0xA000:
            return bank_state[2] * self.BANK_SIZE + (logical_addr - 0x8000)
        elif 0xA000 <= logical_addr < 0xC000:
            return bank_state[3] * self.BANK_SIZE + (logical_addr - 0xA000)
        return None

    def get_default_window_base(self, bank_idx):
        # バンク0はROMヘッダを含む4000H、バンク1は6000H、それ以降は通常切り替え窓2の8000H
        if bank_idx == 0:
            return 0x4000
        elif bank_idx == 1:
            return 0x6000
        else:
            return 0x8000


class Ascii16Mapper(MegaRomMapper):
    """ASCII 16KBマッパー (16KB*2バンク構成)。

    - 4000H-7FFFH: 6000H-6FFFH 書き込みで切替 (セグメント1)
    - 8000H-BFFFH: 7000H-7FFFH 書き込みで切替 (セグメント2)
    """
    NAME = "ASCII16"
    BANK_SIZE = 0x4000  # 16KB

    def get_initial_bank_state(self):
        # リセット直後: ページ1=バンク0, ページ2=バンク0
        return (0, 0)

    def is_switch_address(self, addr):
        return 0x6000 <= addr <= 0x7FFF

    def apply_write(self, current_state, addr, val):
        w0, w1 = current_state
        bank = val & (self.num_banks - 1)
        if 0x6000 <= addr <= 0x6FFF:
            return (bank, w1)
        elif 0x7000 <= addr <= 0x7FFF:
            return (w0, bank)
        return current_state

    def to_phys_offset(self, bank_state, logical_addr):
        if 0x4000 <= logical_addr < 0x8000:
            return bank_state[0] * self.BANK_SIZE + (logical_addr - 0x4000)
        elif 0x8000 <= logical_addr < 0xC000:
            return bank_state[1] * self.BANK_SIZE + (logical_addr - 0x8000)
        return None

    def get_default_window_base(self, bank_idx):
        # バンク0は4000H固定、バンク1以降は切り替えセグメント2の8000Hに配置
        if bank_idx == 0:
            return 0x4000
        else:
            return 0x8000


class KonamiSccMapper(MegaRomMapper):
    """コナミ SCCマッパー (8KB*4バンク構成 + SCC音源レジスタ)。

    - 4000H-5FFFH: 5000H-57FFH 書き込みで切替
    - 6000H-7FFFH: 7000H-77FFH 書き込みで切替
    - 8000H-9FFFH: 9000H-97FFH 書き込みで切替 (3FH書き込みで9800H-9FFFHがSCCレジスタ化)
    - A000H-BFFFH: B000H-B7FFH 書き込みで切替
    """
    NAME = "KONAMI_SCC"
    BANK_SIZE = 0x2000

    def get_initial_bank_state(self):
        return (0, 1, 2, 3)

    def is_switch_address(self, addr):
        return (0x5000 <= addr <= 0x57FF) or (0x7000 <= addr <= 0x77FF) or \
               (0x9000 <= addr <= 0x97FF) or (0xB000 <= addr <= 0xB7FF)

    def apply_write(self, current_state, addr, val):
        w0, w1, w2, w3 = current_state
        bank = val & (self.num_banks - 1)
        if 0x5000 <= addr <= 0x57FF:
            return (bank, w1, w2, w3)
        elif 0x7000 <= addr <= 0x77FF:
            return (w0, bank, w2, w3)
        elif 0x9000 <= addr <= 0x97FF:
            return (w0, w1, bank, w3)
        elif 0xB000 <= addr <= 0xB7FF:
            return (w0, w1, w2, bank)
        return current_state

    def to_phys_offset(self, bank_state, logical_addr):
        # 9800H-9FFFH で SCC レジスタが有効化されている場合は ROM 参照から除外
        if (bank_state[2] & 0x3F) == 0x3F and 0x9800 <= logical_addr < 0xA000:
            return None
        if 0x4000 <= logical_addr < 0x6000:
            return bank_state[0] * self.BANK_SIZE + (logical_addr - 0x4000)
        elif 0x6000 <= logical_addr < 0x8000:
            return bank_state[1] * self.BANK_SIZE + (logical_addr - 0x6000)
        elif 0x8000 <= logical_addr < 0xA000:
            return bank_state[2] * self.BANK_SIZE + (logical_addr - 0x8000)
        elif 0xA000 <= logical_addr < 0xC000:
            return bank_state[3] * self.BANK_SIZE + (logical_addr - 0xA000)
        return None

    def get_default_window_base(self, bank_idx):
        # 4バンク標準配置 (0->4000H, 1->6000H, 2->8000H, 3->A000H)、それ以降は8000H
        if bank_idx == 0:
            return 0x4000
        elif bank_idx == 1:
            return 0x6000
        elif bank_idx == 2:
            return 0x8000
        elif bank_idx == 3:
            return 0xA000
        else:
            return 0x8000


# マッパー識別名とクラスの対応辞書
MAPPER_REGISTRY = {
    "KONAMI": KonamiMapper,
    "ASCII8": Ascii8Mapper,
    "ASCII16": Ascii16Mapper,
    "KONAMI_SCC": KonamiSccMapper,
}

def create_mega_mapper(mapper_name, rom_size):
    """マッパー識別名から対応するマッパーインスタンスを生成する。"""
    if not mapper_name:
        return None
    key = mapper_name.upper().replace("-", "_")
    cls = MAPPER_REGISTRY.get(key)
    if cls:
        return cls(rom_size)
    return None


# =====================================================================
# 出力生成クラス
# =====================================================================
class DisassemblyOutputGenerator:
    """解析結果をもとに、再アセンブル可能な標準 Z80 アセンブラソースを出力するクラス。"""

    def __init__(self, mem: BinaryImage, registry: AddressRegistry, logger: DisasmLogger,
                 input_file, file_format, base_addr, end_addr, header_addr, entry_addr, output_path):
        """ジェネレータを初期化する。

        引数:
            mem (BinaryImage): メモリイメージ
            registry (AddressRegistry): シンボルレジストリ
            logger (DisasmLogger): ロガーインスタンス
            input_file (str): 入力ファイルパス
            file_format (str): ファイル形式 ("ROM", "COM", "BLOAD")
            base_addr (int): 配置開始アドレス
            end_addr (int): 配置終了アドレス (Exclusive: 終端アドレス + 1)
            header_addr (int or None): ROMヘッダアドレス
            entry_addr (int or None): エントリポイントアドレス
            output_path (str): 出力先 asm ファイルパス
        """
        self.mem = mem
        self.registry = registry
        self.logger = logger
        self.input_file = input_file
        self.file_format = file_format
        self.base_addr = base_addr
        self.end_addr = end_addr
        self.header_addr = header_addr
        self.entry_addr = entry_addr
        self.output_path = output_path
        self.decoder = Z80InstructionDecoder(mem, is_com_format=(file_format == "COM"))

    def generate(self):
        """ヘッダ、シンボル定義 (EQU)、および逆アセンブル本文をアセンブリソースとして書き出す。"""
        self.logger.log(f"[*] アセンブリソースを出力中: {self.output_path}")

        bios_symbols = []
        system_work_symbols = []
        user_work_symbols = []
        external_symbols = []

        # バイナリ外のアドレスをカテゴリ別に分類して EQU 定義セクションを生成
        for addr, name in self.registry.labels.items():
            if self.mem.is_valid_address(addr):
                continue
            if addr < 0x4000:
                # 0000H～3FFFH: MSX メインBIOS / 拡張BIOSルーチン
                bios_symbols.append((addr, name))
            elif addr >= 0xF380:
                # F380H～FFFFH: MSX システムワークエリア
                system_work_symbols.append((addr, name))
            elif name.startswith("WORK_") or (0xC000 <= addr < 0xF380):
                # C000H～F37FH: 一般ユーザーRAMワークエリア
                user_work_symbols.append((addr, name))
            else:
                # その他の外部参照アドレス
                external_symbols.append((addr, name))

        with open(self.output_path, "w", encoding="utf-8") as out:
            # 表示用のアドレス範囲文字列 (開始アドレス - 最終包含アドレス)
            range_str = f"{format_asm_hex(self.base_addr)} - {format_asm_hex(self.mem.last_addr)}"

            out.write("; " + "=" * 70 + "\n")
            out.write("; MSX Z80 Intelligent Disassembler Output\n")
            out.write(f"; Source: {os.path.basename(self.input_file)}\n") 
            out.write(f"; Format: {self.file_format}\n")
            out.write(f"; Range : {range_str}\n")
            if self.header_addr is not None:
                out.write(f"; Header: {format_asm_hex(self.header_addr)}\n")
            if self.entry_addr is not None:
                out.write(f"; Entry : {format_asm_hex(self.entry_addr)}\n")
            out.write("; " + "=" * 70 + "\n\n")

            # MSX BIOS およびシステムフックの EQU 出力
            if bios_symbols:
                out.write("; === MSX BIOS & System Hooks ===\n")
                for addr, name in sorted(bios_symbols, key=lambda x: x[0]):
                    out.write(f"{name:16} EQU {format_asm_hex(addr)}\n")
                out.write("\n")

            # MSX システムワークエリア (F380H～) の EQU 出力
            if system_work_symbols:
                out.write("; === System Work Area ===\n")
                for addr, name in sorted(system_work_symbols, key=lambda x: x[0]):
                    sz = self.registry.var_sizes.get(addr, 0)
                    sz_cmt = f" ; {sz} byte{'s' if sz > 1 else ''}" if sz > 0 else ""
                    out.write(f"{name:16} EQU {format_asm_hex(addr)}{sz_cmt}\n")
                out.write("\n")

            # ユーザーRAMワーク領域 (C000H～) の EQU 出力
            if user_work_symbols:
                out.write("; === User Work Area (RAM) ===\n")
                sorted_uw = sorted(user_work_symbols, key=lambda x: x[0])
                for i, (addr, name) in enumerate(sorted_uw):
                    size = self.registry.var_sizes.get(addr, 0)
                    diff = None
                    if i + 1 < len(sorted_uw):
                        diff = sorted_uw[i + 1][0] - addr
                    if size == 2: comment = "; 2 bytes (word)"
                    elif size == 1: comment = "; 1 byte"
                    elif diff and diff > 1: comment = f"; {diff} bytes"
                    else: comment = "; 1 byte"
                    out.write(f"{name:16} EQU {format_asm_hex(addr)}    {comment}\n")
                out.write("\n")

            # 外部シンボルの EQU 出力
            if external_symbols:
                out.write("; === External Symbols ===\n")
                for addr, name in sorted(external_symbols, key=lambda x: x[0]):
                    out.write(f"{name:16} EQU {format_asm_hex(addr)}\n")
                out.write("\n")

            if self.mem.is_megarom:
                # -------------------------------------------------------------
                # メガロム時の逆アセンブル出力: バンクごとに分割して順次出力
                # -------------------------------------------------------------
                bank_size = self.mem.mapper.BANK_SIZE
                num_banks = self.mem.mapper.num_banks
                total_phys = len(self.mem.raw_bytes)

                for bank_idx in range(num_banks):
                    bank_phys_start = bank_idx * bank_size
                    bank_phys_end = min(bank_phys_start + bank_size, total_phys)
                    window_base = self.mem.mapper.get_default_window_base(bank_idx)
                    window_end = window_base + bank_size - 1

                    # 該当バンク用の仮想MMU状態をアクティブに設定
                    # ASCII16 (要素数2) の場合は 8000H を窓1として扱い、8KBマッパーでは窓2として扱う
                    test_state = list(self.mem.mapper.get_initial_bank_state())
                    if len(test_state) == 2:
                        w_idx = 0 if window_base == 0x4000 else 1
                    else:
                        w_idx = 0 if window_base == 0x4000 else (1 if window_base == 0x6000 else 2)

                    if w_idx < len(test_state):
                        test_state[w_idx] = bank_idx
                    bank_state = tuple(test_state)
                    self.mem.set_active_bank_state(bank_state)

                    # バンク境界ヘッダの出力
                    out.write("; " + "=" * 70 + "\n")
                    out.write(f"; BANK {bank_idx:02X} (Logical: {format_asm_hex(window_base)} - {format_asm_hex(window_end)} / "
                              f"Phys: {format_asm_hex(bank_phys_start, 5)} - {format_asm_hex(bank_phys_end - 1, 5)})\n")
                    out.write("; " + "=" * 70 + "\n")
                    out.write(f"    ORG {format_asm_hex(window_base)}\n\n")

                    phys = bank_phys_start
                    while phys < bank_phys_end:
                        offset_in_bank = phys - bank_phys_start
                        cur_pc = window_base + offset_in_bank

                        # バンク0 先頭の MSX ROM 'AB' ヘッダ構造の整形出力
                        if bank_idx == 0 and offset_in_bank == 0:
                            if self.mem.get_byte_phys(phys) == 0x41 and self.mem.get_byte_phys(phys + 1) == 0x42:
                                out.write("\nROM_HEADER:\n")
                                out.write('    db  "AB"\n')
                                init_p = self.mem.get_byte_phys(phys + 2) | (self.mem.get_byte_phys(phys + 3) << 8)
                                stmt_p = self.mem.get_byte_phys(phys + 4) | (self.mem.get_byte_phys(phys + 5) << 8)
                                dev_p  = self.mem.get_byte_phys(phys + 6) | (self.mem.get_byte_phys(phys + 7) << 8)
                                text_p = self.mem.get_byte_phys(phys + 8) | (self.mem.get_byte_phys(phys + 9) << 8)

                                def get_l(a):
                                    return self.registry.get_label(a, bank_state=bank_state) if a else "0000H"

                                out.write(f"    dw  {get_l(init_p)} ; INIT\n")
                                out.write(f"    dw  {get_l(stmt_p)} ; STATEMENT\n")
                                out.write(f"    dw  {get_l(dev_p)}  ; DEVICE\n")
                                out.write(f"    dw  {get_l(text_p)} ; TEXT\n")
                                reserved = [format_asm_hex(self.mem.get_byte_phys(phys + 10 + i), 2) for i in range(6)]
                                out.write(f"    db  {', '.join(reserved)} ; Reserved\n\n")
                                phys += 16
                                continue

                        # 物理ラベルの出力
                        phys_lbl = self.registry.get_phys_label(phys)
                        if phys_lbl:
                            comment = " ; [Uncalled code]" if phys in self.registry.phys_uncalled_entries else ""
                            out.write(f"\n{phys_lbl}:{comment}\n")

                        # 命令 (CODE) と静的データ (DATA / MERGE) の出力
                        if self.mem.has_attribute_phys(phys, "CODE"):
                            length, _, text, _, _, _, _ = self.decoder.decode(
                                cur_pc,
                                lambda a: self.registry.get_label(a, bank_state=bank_state)
                            )
                            out.write(f"    {text}\n")
                            phys += length
                        else:
                            # DATA領域: 最大16バイト単位で db 文にまとめて出力
                            db_bytes = [self.mem.get_byte_phys(phys)]
                            phys += 1
                            while phys < bank_phys_end and not self.mem.has_attribute_phys(phys, "CODE"):
                                if self.registry.get_phys_label(phys):
                                    break
                                if len(db_bytes) >= 16:
                                    break
                                db_bytes.append(self.mem.get_byte_phys(phys))
                                phys += 1

                            tokens = [format_asm_hex(b, 2) for b in db_bytes]
                            out.write(f"    db  {', '.join(tokens)}\n")

                    out.write("\n")
            else:
                # -------------------------------------------------------------
                # 通常ROM / COM / BLOAD 時の逆アセンブル出力 (フラット出力)
                # -------------------------------------------------------------
                # 通常カートリッジROMの場合、スロット切り替え後の実行状態
                # (Page 1 と Page 2 の双方が DEV_ROM として接続された状態) に仮想スロットを同期
                if self.file_format == "ROM":
                    cart_active_slot_state = (
                        (SLOT_MAIN_ROM, SLOT_CART, SLOT_CART, SLOT_MAIN_RAM),
                        (DEV_BIOS, DEV_ROM, DEV_ROM, DEV_RAM)
                    )
                    self.mem.set_active_slot_state(cart_active_slot_state)

                out.write(f"    ORG {format_asm_hex(self.base_addr)}\n\n")

                pc = self.base_addr
                while pc < self.mem.end_addr:
                    # MSX ROM 'AB' ヘッダ構造の整形出力 (INIT, STATEMENT, DEVICE, TEXT)
                    if self.header_addr is not None and pc == self.header_addr:
                        # 'A' = 41H, 'B' = 42H のシグネチャ照合
                        if self.mem.get_byte(pc) == 0x41 and self.mem.get_byte(pc + 1) == 0x42:
                            out.write("\nROM_HEADER:\n")
                            out.write('    db  "AB"\n')
                            init_p = self.mem.get_word(pc + 2)  # 初期化ルーチンアドレス
                            stmt_p = self.mem.get_word(pc + 4)  # 拡張ステートメントハンドラアドレス
                            dev_p  = self.mem.get_word(pc + 6)  # 拡張デバイスハンドラアドレス
                            text_p = self.mem.get_word(pc + 8)  # BASICプログラムテキストアドレス

                            def get_l(a):
                                return self.registry.get_label(a) if a else "0000H"

                            out.write(f"    dw  {get_l(init_p)} ; INIT\n")
                            out.write(f"    dw  {get_l(stmt_p)} ; STATEMENT\n")
                            out.write(f"    dw  {get_l(dev_p)}  ; DEVICE\n")
                            out.write(f"    dw  {get_l(text_p)} ; TEXT\n")
                            reserved = [format_asm_hex(self.mem.get_byte(pc + 10 + i), 2) for i in range(6)]
                            out.write(f"    db  {', '.join(reserved)} ; Reserved\n\n")
                            pc += 16
                            continue

                    # 行頭ラベルの出力
                    if pc in self.registry.labels:
                        label_name = self.registry.labels[pc]
                        comment = " ; [Uncalled code]" if pc in self.registry.uncalled_entries else ""
                        out.write(f"\n{label_name}:{comment}\n")

                    # 命令 (CODE) と静的データ (DATA / MERGE) の切り替え出力
                    phys = pc - self.base_addr
                    if self.mem.has_attribute(pc, "CODE"):
                        length, _, text, _, _, _, _ = self.decoder.decode(pc, self.registry.get_label)
                        out.write(f"    {text}\n")
                        pc += length
                    else:
                        # DATA領域: スロット状態に左右されずROM物理データから直接バイトを取得して出力
                        db_bytes = [self.mem.get_byte_phys(phys)]
                        pc += 1
                        phys += 1
                        while pc < self.mem.end_addr and not self.mem.has_attribute(pc, "CODE"):
                            if self.header_addr is not None and pc == self.header_addr:
                                break
                            if pc in self.registry.labels:
                                break
                            if len(db_bytes) >= 16:
                                break
                            db_bytes.append(self.mem.get_byte_phys(phys))
                            pc += 1
                            phys += 1

                        tokens = [format_asm_hex(b, 2) for b in db_bytes]
                        out.write(f"    db  {', '.join(tokens)}\n")


# =====================================================================
# メイン処理統括クラス
# =====================================================================
class MsxDisassembler:
    """バイナリの形式判定、解析コンポーネントの連携、最終レポート出力を統括するメインクラス。"""

    def __init__(self, input_file, output_file, base_addr=0x4000, header_addr=None,
                 format_override=None, mapper_name=None, extra_entries=None, extra_tables=None,
                 enable_gap_scan=False, merge_limit=2):
        """ディスアセンブラの実行パラメータを設定する。

        引数:
            input_file (str): 入力バイナリパス
            output_file (str): 出力 asm ファイルパス
            base_addr (int): 配置開始アドレス
            header_addr (int or None): ROMヘッダアドレス
            format_override (str or None): "COM", "BLOAD" などの強制指定
            mapper_name (str or None): マッパー名
            extra_entries (list[int]): 手動指定エントリポイント
            extra_tables (list[tuple]): 手動指定ジャンプテーブル [(base, count), ...]
            enable_gap_scan (bool): 未参照コードブロック回収を行うか
            merge_limit (int): DATAマージ上限バイト数
        """
        self.input_file = input_file
        self.output_file = output_file
        self.log_file = os.path.splitext(output_file)[0] + ".log"
        self.base_addr = base_addr
        self.header_addr = header_addr
        self.format_override = format_override
        self.extra_entries = extra_entries or []
        self.extra_tables = extra_tables or []
        self.mapper_name = mapper_name
        self.mapper = None  # 初期状態ではマッパーなし (通常ROM/COM/BLOAD時はNoneのまま)
        self.enable_gap_scan = enable_gap_scan
        self.merge_limit = merge_limit

        self.logger = DisasmLogger(self.log_file)
        self.file_format = "ROM"
        self.end_addr = None        # Exclusive (終端アドレス + 1)
        self.primary_entry = None

    def run(self):
        """バイナリ読み込み、フォーマット判別、フロー解析、ソース出力を一連で実行する。"""
        if not os.path.exists(self.input_file):
            print(f"[-] エラー: 入力ファイル '{self.input_file}' が存在しません。")
            sys.exit(1)

        with open(self.input_file, "rb") as f:
            raw_data = bytearray(f.read())

        file_size = len(raw_data)
        data = raw_data

        is_bload = False
        is_com = False

        # バイナリフォーマット (BLOAD, COM, ROM) の自動判別
        if self.format_override == "BLOAD":
            is_bload = True
        elif self.format_override == "COM":
            is_com = True
        else:
            _, ext = os.path.splitext(self.input_file.lower())
            if ext == ".com":
                is_com = True
            elif file_size >= 7 and raw_data[0] == 0xFE:
                # BLOAD ヘッダ (先頭バイト FEH) の構造検証
                b_start = raw_data[1] | (raw_data[2] << 8)
                b_end   = raw_data[3] | (raw_data[4] << 8)
                if b_end >= b_start and file_size == 7 + (b_end - b_start + 1):
                    is_bload = True

        # BLOAD 形式: 先頭7バイトのヘッダ (FEH, 開始アドレス, 終了アドレス, 実行開始アドレス) を解析
        if is_bload and file_size >= 7 and raw_data[0] == 0xFE:
            self.file_format = "BLOAD"
            b_start = raw_data[1] | (raw_data[2] << 8)
            b_end   = raw_data[3] | (raw_data[4] << 8)
            b_exec  = raw_data[5] | (raw_data[6] << 8)
            self.base_addr = b_start
            data = raw_data[7: 7 + (b_end - b_start + 1)]
            file_size = len(data)
            # 内部終端アドレスは Exclusive (末尾 + 1) で保持
            self.end_addr = self.base_addr + file_size
            self.primary_entry = b_exec

        # MSX-DOS COM 形式: 0100H 配置、エントリポイント 0100H 固定
        elif is_com:
            self.file_format = "COM"
            self.base_addr = 0x0100
            self.end_addr = 0x0100 + file_size
            self.primary_entry = 0x0100

        # 一般カートリッジ ROM 形式
        else:
            self.file_format = "ROM"
            self.end_addr = self.base_addr + file_size

        # 表示用のアドレス範囲 (開始アドレス - 最終包含アドレス)
        inclusive_end = self.end_addr - 1
        range_str = f"{format_asm_hex(self.base_addr)} - {format_asm_hex(inclusive_end)}"

        self.logger.log("=" * 70)
        self.logger.log(" MSX Z80 Intelligent Disassembler (msx_disasm)")
        self.logger.log("=" * 70)
        self.logger.log(f"[*] 入力ファイル    : {self.input_file} ({file_size} bytes)")
        self.logger.log(f"[*] フォーマット    : {self.file_format}")
        self.logger.log(f"[*] アドレス範囲    : {range_str}")
        self.logger.log(f"[*] 出力ファイル    : {self.output_file}")
        self.logger.log(f"[*] マッパー名      : {self.mapper_name}")

        # メガロムマッパーの生成判定
        if self.mapper_name:
            self.mapper = create_mega_mapper(self.mapper_name, file_size)
            if self.mapper:
                self.file_format = f"MEGAROM ({self.mapper.NAME})"
                self.logger.log(f"[*] メガロムマッパー: {self.mapper.NAME} ({self.mapper.num_banks} バンク)")

        # メモリイメージとシンボルレジストリの生成
        mem = BinaryImage(data, self.base_addr, self.logger, mapper=self.mapper)
        registry = AddressRegistry(mem, self.logger)
        analyser = Z80FlowAnalyser(mem, registry, self.logger, max_merge_limit=self.merge_limit)
        # COMフォーマット時のフラグをデコーダへ設定
        analyser.decoder.is_com_format = (self.file_format == "COM")

        header_entries = []
        is_rom_header = False

        # MSX カートリッジ ROM の "AB" ヘッダ自動検出
        # 通常ROMおよびメガロム形式の双方を対象に、初期エントリポイント (INIT) を特定する
        if self.file_format == "ROM" or self.mapper is not None:
            actual_header_addr = self.header_addr if self.header_addr is not None else self.base_addr
            hdr_offset = actual_header_addr - self.base_addr
            self.logger.log(f"[*] ROMヘッダ検査   : {format_asm_hex(actual_header_addr)} (オフセット: {format_asm_hex(hdr_offset)})")
            if 0 <= hdr_offset <= file_size - 16 and data[hdr_offset:hdr_offset+2] == b"AB":
                is_rom_header = True
                self.header_addr = actual_header_addr
                # 検出されたヘッダ位置に基づいてメモリ空間のスロット構成を即座に再同期
                mem.configure_slot_by_header(actual_header_addr)

                init_p = data[hdr_offset + 2] | (data[hdr_offset + 3] << 8)
                stmt_p = data[hdr_offset + 4] | (data[hdr_offset + 5] << 8)
                dev_p  = data[hdr_offset + 6] | (data[hdr_offset + 7] << 8)
                text_p = data[hdr_offset + 8] | (data[hdr_offset + 9] << 8)

                self.logger.log("[+] MSX ROMヘッダ ('AB') を検出:")
                if init_p:
                    self.logger.log(f"    - INIT ルーチン   : {format_asm_hex(init_p)}")
                    header_entries.append((init_p, "INIT"))
                    self.primary_entry = init_p
                if stmt_p:
                    self.logger.log(f"    - STATEMENT コール: {format_asm_hex(stmt_p)}")
                    header_entries.append((stmt_p, "STATEMENT"))
                if dev_p:
                    self.logger.log(f"    - DEVICE コール   : {format_asm_hex(dev_p)}")
                    header_entries.append((dev_p, "DEVICE"))
                if text_p:
                    self.logger.log(f"    - BASIC TEXT      : {format_asm_hex(text_p)}")

        # 初期エントリポイントの決定
        initial_entries = []
        initial_bstate = mem.mapper.get_initial_bank_state() if mem.is_megarom else None

        if is_rom_header:
            for addr, lbl in header_entries:
                if mem.is_megarom:
                    # メガロム時: 初期バンク状態における物理ROMオフセットを特定して物理ラベルに登録
                    phys = mem.to_phys(addr, bank_state=initial_bstate)
                    if phys is not None and mem.is_valid_phys(phys):
                        registry.phys_labels[phys] = lbl
                    # グローバル参照用としても登録
                    registry.labels[addr] = lbl
                    initial_entries.append((addr, initial_bstate))
                else:
                    # 通常ROM時: 論理アドレスでラベル登録
                    registry.labels[addr] = lbl
                    initial_entries.append(addr)
        else:
            entry = self.primary_entry if self.primary_entry else self.base_addr
            if mem.is_megarom:
                phys = mem.to_phys(entry, bank_state=initial_bstate)
                if phys is not None and mem.is_valid_phys(phys):
                    registry.phys_labels[phys] = "START"
                registry.labels[entry] = "START"
                initial_entries.append((entry, initial_bstate))
            else:
                registry.labels[entry] = "START"
                initial_entries.append(entry)

        # コマンドラインから追加指定されたエントリポイントの登録
        for extra in self.extra_entries:
            if mem.is_valid_address(extra):
                initial_entries.append(extra)
                registry.register_address(extra, is_code=True)

        # 手動指定されたジャンプテーブルの展開と分岐先収集
        for t_base, t_count in self.extra_tables:
            if mem.is_valid_address(t_base):
                registry.register_address(t_base)
                cur_ptr = t_base
                manual_targets = []
                for _ in range(t_count):
                    if not mem.is_valid_address(cur_ptr):
                        break
                    tgt = mem.get_word(cur_ptr)
                    if mem.is_valid_address(tgt) and tgt not in [0x0000, 0xFFFF]:
                        registry.register_address(tgt, is_code=True)
                        initial_entries.append(tgt)
                        manual_targets.append(tgt)
                    cur_ptr += 2
                if manual_targets:
                    tbl_end = cur_ptr - 1
                    min_tgt = min(manual_targets)
                    max_tgt = max(manual_targets)
                    self.logger.log(
                        f"[+] 手動指定ジャンプテーブルを展開: {format_asm_hex(t_base)} - {format_asm_hex(tbl_end)} "
                        f"({len(manual_targets)}/{t_count} エントリ回収)"
                    )
                    self.logger.log(
                        f"    - 分岐先範囲: {format_asm_hex(min_tgt)} - {format_asm_hex(max_tgt)}"
                    )

        # 実行フロー追跡の実行
        analyser.analyze_flow(initial_entries)

        # 未参照コードブロック (CODEギャップ) の走査回収
        if self.enable_gap_scan:
            self.logger.log("[*] 未到達コードブロックのスキャンを実行...")
            analyser.run_gap_sweep()

        # 命令先頭マップの構築 (命令内オフセット参照・SMCの解決用)
        registry.populate_instruction_map()

        # WORKに隣接する未参照DATAのマージ処理
        analyser.merge_unreferenced_work_data()

        # 解析結果統計レポートの出力 (メモリイメージとシンボルレジストリの双方を渡して正確に集計)
        self._print_report(mem, registry)

        # アセンブリソースファイルの生成
        generator = DisassemblyOutputGenerator(
            mem, registry, self.logger,
            self.input_file, self.file_format, self.base_addr, self.end_addr,
            self.header_addr, self.primary_entry, self.output_file
        )
        generator.generate()
        self.logger.log(f"[+] 完了しました: {self.output_file}")

    def _print_report(self, mem: BinaryImage, registry: AddressRegistry):
        """解析後のメモリ・リソース使用状況をROM領域とRAM領域に厳密に分離して集計・出力する。

        【集計仕様】
        1. ROMセクション (物理カートリッジROM実体):
           - 命令コード (CODE): 実行パスにより確定した命令バイト数
           - 静的データ (DATA): テーブル、グラフィック、テキスト等のデータバイト数
           - マージ領域 (MERGE): パディング等の無参照データ統合バイト数
           - 未参照 / 空き領域: 00H または FFH が連続する未使用パディング領域
        2. RAMセクション (MSX メインRAM空間):
           - ユーザーRAMワーク (C000H～F37FH、またはPage 2のRAM領域):
             プログラムが変数・フラグ・バッファとして動的に書き込み参照した実サイズとアドレス範囲
           - システムワークエリア (F380H～FFFFH):
             アクセスが確認された MSX システム変数 / フックのシンボル点数
           - RAM展開コード (RAM_CODE):
             LDIR 等で ROM から RAM へ動的転送されて実行されるルーチンのサイズ総計
        """
        # -------------------------------------------------------------
        # 1. ROM領域 (物理ROM) の集計
        # -------------------------------------------------------------
        total_rom_size = len(mem.raw_bytes)
        code_bytes = sum(1 for attrs in mem.rom_attributes if "CODE" in attrs)
        merge_bytes = sum(1 for attrs in mem.rom_attributes if "MERGE" in attrs)
        data_bytes = sum(
            1 for attrs in mem.rom_attributes
            if "DATA" in attrs and "CODE" not in attrs and "MERGE" not in attrs
        )

        # -------------------------------------------------------------
        # 2. RAM領域 (64KB空間) の集計
        # -------------------------------------------------------------
        # RAM属性配列から WORK, BUFFER, RAM_CODE を直接集計
        ram_work_addrs = set()
        ram_code_addrs = set()
        for a in range(0x10000):
            attrs = mem.ram_attributes[a]
            if "WORK" in attrs or "BUFFER" in attrs:
                ram_work_addrs.add(a)
            if "RAM_CODE" in attrs:
                ram_code_addrs.add(a)

        # レジストリに登録されたワーク変数アドレスも合算
        for addr, name in registry.labels.items():
            if name.startswith("WORK_") or (addr >= 0xC000 and not mem.is_rom_address(addr)):
                sz = registry.var_sizes.get(addr, 1)
                for i in range(max(1, sz)):
                    ram_work_addrs.add((addr + i) & 0xFFFF)

        # ユーザーRAM領域 (C000H～F37FH、およびPage 2のRAM領域) の抽出
        user_ram_addrs = sorted([a for a in ram_work_addrs if (0xC000 <= a < 0xF380) or (0x8000 <= a < 0xC000 and not mem.is_rom_address(a))])
        system_work_addrs = sorted([a for a in ram_work_addrs if a >= 0xF380])

        user_ram_bytes = len(user_ram_addrs)
        user_ram_range_str = "None"
        if user_ram_addrs:
            min_u = min(user_ram_addrs)
            max_u = max(user_ram_addrs)
            span_size = (max_u - min_u + 1)
            user_ram_range_str = f"{format_asm_hex(min_u)} - {format_asm_hex(max_u)} (スパン: {span_size} bytes)"

        ram_code_bytes = len(ram_code_addrs)
        ram_code_range_str = "None"
        if ram_code_addrs:
            min_c = min(ram_code_addrs)
            max_c = max(ram_code_addrs)
            ram_code_range_str = f"{format_asm_hex(min_c)} - {format_asm_hex(max_c)}"

        # -------------------------------------------------------------
        # 3. 整形レポート出力
        # -------------------------------------------------------------
        self.logger.log("=" * 70)
        self.logger.log(" 解析統計レポート")
        self.logger.log("=" * 70)
        self.logger.log(f"[*] 対象バイナリ総容量            : {total_rom_size:6} bytes ({format_asm_hex(total_rom_size)})")

        self.logger.log("\n[ ROM 物理セクション使用状況 ]")
        code_pct = (code_bytes / total_rom_size * 100.0) if total_rom_size > 0 else 0.0
        data_pct = (data_bytes / total_rom_size * 100.0) if total_rom_size > 0 else 0.0
        self.logger.log(f"    - 命令コード (CODE) サイズ総計 : {code_bytes:6} bytes ({format_asm_hex(code_bytes)}) [{code_pct:5.1f}%]")
        self.logger.log(f"    - 静的データ (DATA) サイズ総計 : {data_bytes:6} bytes ({format_asm_hex(data_bytes)}) [{data_pct:5.1f}%]")
        if self.merge_limit > 0 and merge_bytes > 0:
            self.logger.log(f"    - DATA統合 (MERGE) サイズ総計  : {merge_bytes:6} bytes ({format_asm_hex(merge_bytes)})")

        self.logger.log("\n[ RAM ワーク・実行セクション使用状況 ]")
        self.logger.log(f"    - ユーザーRAMワーク実使用量   : {user_ram_bytes:6} bytes ({format_asm_hex(user_ram_bytes)})")
        self.logger.log(f"      配置範囲                     : {user_ram_range_str}")
        self.logger.log(f"    - システムワーク参照シンボル数 : {len(system_work_addrs):6} 点 (F380H～FFFFH)")
        if ram_code_bytes > 0:
            self.logger.log(f"    - RAM展開コード (RAM_CODE)     : {ram_code_bytes:6} bytes ({format_asm_hex(ram_code_bytes)})")
            self.logger.log(f"      配置範囲                     : {ram_code_range_str}")

        self.logger.log("=" * 70)


# =====================================================================
# 引数解析
# =====================================================================
def parse_hex_val(val_str):
    """コマンドラインで指定された 16 進数文字列 ('4000', '4000H', '0x4000') を整数に変換する。

    引数:
        val_str (str): 変換対象の文字列

    戻り値:
        int or None: 変換された整数値。無効な形式の場合は None
    """
    if not val_str:
        return None
    val_str = val_str.strip().rstrip("hH")
    try:
        return int(val_str, 16)
    except ValueError:
        return None


def parse_arguments():
    """コマンドライン引数を解析し、実行パラメータのタプルを返す。"""
    parser = argparse.ArgumentParser(
        description="MSX Z80 Intelligent Disassembler (msx_disasm)",
        add_help=False
    )
    parser.add_argument("file_pos", nargs="?", default=None, help="入力ファイルパス")
    parser.add_argument("-i", "--input", dest="file_opt", help="入力ファイルパス")
    parser.add_argument("-o", "--output", default=None, help="出力ファイルパス")
    parser.add_argument("-a", "--address", default="4000", help="配置開始アドレス (16進数、デフォルト: 4000)")
    parser.add_argument("-h", "--header", default=None, help="ROMヘッダアドレス (16進数)")
    parser.add_argument("-e", "--entry", action="append", default=[], help="追加エントリポイント (16進数、複数指定可)")
    parser.add_argument("-t", "--table", action="append", default=[], help="ジャンプテーブル手動指定 (書式: ADDR:COUNT 例: -t 7859H:9)")
    parser.add_argument("--gap-scan", action="store_true", help="CODEブロック間の未参照領域を追加走査する")
    parser.add_argument("--merge-limit", type=int, default=2, help="WORK末尾の無参照DATAマージ上限バイト数 (デフォルト: 2)")
    parser.add_argument("-c", "--com", action="store_true", help="COM形式指定 (0100H配置)")
    parser.add_argument("-m", "--mapper", default=None, help="メガロムマッパー形式 (KONAMI, ASCII8, ASCII16, KONAMI_SCC)")
    parser.add_argument("-b", "--bload", action="store_true", help="BLOAD形式指定")
    parser.add_argument("--help", action="help", help="ヘルプを表示")

    args = parser.parse_args()

    input_path = args.file_opt or args.file_pos
    if not input_path:
        parser.print_help()
        sys.exit(1)

    output_path = args.output or (os.path.splitext(input_path)[0] + ".asm")
    base_addr = parse_hex_val(args.address)
    header_addr = parse_hex_val(args.header) if args.header else None
    extra_entries = [parse_hex_val(e) for e in args.entry if parse_hex_val(e) is not None]

    extra_tables = []
    for t_str in args.table:
        if ":" in t_str:
            a_part, c_part = t_str.split(":", 1)
            t_addr = parse_hex_val(a_part)
            try:
                t_count = int(c_part, 16) if c_part.lower().endswith("h") else int(c_part, 10)
                if t_addr is not None and t_count > 0:
                    extra_tables.append((t_addr, t_count))
            except ValueError:
                pass

    format_override = None
    if args.com:
        format_override = "COM"
    elif args.bload:
        format_override = "BLOAD"

    return (input_path, output_path, base_addr, header_addr,
            format_override, args.mapper, extra_entries, extra_tables, args.gap_scan, args.merge_limit)


# =====================================================================
# メインエントリポイント
# =====================================================================
if __name__ == "__main__":
    (in_f, out_f, base_a, hdr_a,
     fmt_o, map_n, extra_e, extra_t, gap_scan_opt, merge_lim) = parse_arguments()

    disasm = MsxDisassembler(
        in_f, out_f,
        base_addr=base_a,
        header_addr=hdr_a,
        format_override=fmt_o,
        mapper_name=map_n,
        extra_entries=extra_e,
        extra_tables=extra_t,
        enable_gap_scan=gap_scan_opt,
        merge_limit=merge_lim
    )
    disasm.run()
