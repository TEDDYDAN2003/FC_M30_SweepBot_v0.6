//+------------------------------------------------------------------+
//|                                 FC_SweepLineReaction_Tester.mq5  |
//|      FC Pullback Liquidity-Sweep + EMA 9/21 Reaction EA (v1.00)  |
//|        Exact MT5 Strategy Tester Parity with lrbot v0.5.0        |
//+------------------------------------------------------------------+
#property copyright "FC Line Reaction Bot (lrbot v0.5.0 Parity)"
#property version   "1.00"
#property description "Symbol-agnostic Institutional Pullback Liquidity-Sweep + EMA 9/21 Reaction EA."
#property description "Mirrors lrbot v0.5.0 config.yaml: M30 default, H1+H4 alignment, DST London+NY Prime,"
#property description "tight sweep-wick invalidation SL (1.15-1.75 ATR), sweep-level early exit & 1.75R TP."

#include <Trade\Trade.mqh>

//+------------------------------------------------------------------+
//| Enumerations                                                     |
//+------------------------------------------------------------------+
enum ENUM_SERVER_UTC_MODE
{
   SERVER_UTC_ZERO         = 0,  // UTC+0 Year-Round (Exness, etc.)
   SERVER_NY_CLOSE_AUTO_DST = 1, // UTC+2 Winter / UTC+3 US-DST (IC Markets, FTMO, Pepperstone)
   SERVER_MANUAL_OFFSET    = 2   // Custom Fixed UTC Offset (hours)
};

enum ENUM_SIZING_MODE
{
   SIZE_RISK_PERCENT = 0, // Risk % of Account Balance per Trade (Recommended)
   SIZE_FIXED_USD    = 1, // Fixed Account Currency Risk per Trade (e.g. $100 = 1R)
   SIZE_FIXED_LOTS   = 2  // Fixed Lot Size (matches config.yaml lots)
};

//+------------------------------------------------------------------+
//| Input Parameters (Exact Defaults from lrbot v0.5.0 config.yaml)  |
//+------------------------------------------------------------------+
input group "=== 1. Core & Higher-Timeframe Order Flow ==="
input ulong                InpMagicNumber        = 26112840;   // Magic Number (isolated from other EAs)
input int                  InpEmaFast            = 9;          // Fast EMA Period (9)
input int                  InpEmaSlow            = 21;         // Slow EMA Period (21)
input int                  InpEmaMacro           = 50;         // Macro EMA Period (50, H1 stack)
input int                  InpAtrPeriod          = 14;         // Wilder ATR Period (14)
input bool                 InpRequireH1Align     = true;       // Require H1 EMA 9/21/50 Stack Alignment
input bool                 InpRequireH4Align     = true;       // Require H4 EMA 9/21 Alignment

input group "=== 2. Pullback Liquidity-Sweep + EMA 9/21 Reaction ==="
input int                  InpSweepLookback      = 12;         // Local Liquidity Pool Lookback Bars (12 on M30 = 6h)
input double               InpMinWickRatio       = 0.35;       // Min Rejection Wick Ratio (>= 35% of bar range)
input double               InpMinRangeAtr        = 0.60;       // Min Sweep Bar Range in ATR (skip micro-dojis)
input bool                 InpRequireEmaZone     = true;       // Require Sweep at EMA 9/21 Dynamic Zone
input double               InpEma9TolAtr         = 0.15;       // EMA 9 Contact Tolerance (ATR)
input double               InpEma21CloseTolAtr   = 0.50;       // Max Close Penetration Past EMA 21 (ATR)
input bool                 InpRequireTrendColor  = false;      // Require Sweep Bar Close Color == Trend Direction
input double               InpMaxSpreadAtr       = 0.16;       // Max Spread / ATR Ratio (symbol-agnostic cost guard)
input double               InpMaxSpreadPrice     = 0.0;        // Optional Hard Max Spread in Price (0 = off)
input int                  InpCooldownBars       = 4;          // Cooldown Bars After Entry (4 on M30 = 2h)

input group "=== 3. Tight Sweep-Wick SL, Early Invalidation & Realistic TP ==="
input double               InpSlBufferAtr        = 0.25;       // SL Buffer Past Sweep Wick Tip (ATR)
input double               InpMinSlAtr           = 1.15;       // Min Stop-Loss Distance (ATR)
input double               InpMaxSlAtr           = 1.75;       // Max Stop-Loss Distance (ATR, never distant swings)
input double               InpTpRR               = 1.75;       // Take-Profit Reward-to-Risk Ratio (1.75R)
input bool                 InpEarlyExitSweepFail = true;       // Active Early Exit: Parent Bar Closes Past Swept Level
input double               InpSweepFailBufAtr    = 0.10;       // Early-Invalidation Close Cushion Past Swept Level (ATR)
input double               InpBreakevenRR        = 0.0;        // Optional Breakeven Trigger in R (0.0 = off)

input group "=== 4. Institutional Sessions & DST (London + Prime NY) ==="
input bool                 InpUseSessionFilter   = true;       // Trade Only Prime Institutional Sessions (DST-aware)
input ENUM_SERVER_UTC_MODE InpServerUtcMode      = SERVER_NY_CLOSE_AUTO_DST; // Broker Server Clock (Use SERVER_UTC_ZERO on Exness/Deriv)
input int                  InpManualUtcOffsetHr  = 0;          // Manual Server UTC Offset (only if SERVER_MANUAL_OFFSET)
input int                  InpLondonStartMin     = 480;        // London Start (UK local minutes: 480 = 08:00)
input int                  InpLondonEndMin       = 990;        // London End (UK local minutes: 990 = 16:30)
input int                  InpNyStartMin         = 480;        // NY Start (US Eastern minutes: 480 = 08:00)
input int                  InpNyEndMin           = 870;        // NY Prime End (US Eastern minutes: 870 = 14:30)
input bool                 InpBlockRollover      = true;       // Block Daily Rollover Window (21:55-23:05 UTC)
input int                  InpRolloverStartUtcM  = 1315;       // Rollover Start UTC Minutes (21:55 = 1315)
input int                  InpRolloverEndUtcM    = 1385;       // Rollover End UTC Minutes (23:05 = 1385)

input group "=== 5. Position Sizing & Execution Safety ==="
input ENUM_SIZING_MODE     InpSizingMode         = SIZE_RISK_PERCENT; // Position Sizing Mode
input double               InpRiskPercent        = 1.0;        // Risk % per Trade (when SIZE_RISK_PERCENT)
input double               InpRiskUsd            = 100.0;      // Risk Amount in Account Currency (when SIZE_FIXED_USD)
input double               InpFixedLots          = 0.10;       // Fixed Lot Size (when SIZE_FIXED_LOTS)
input int                  InpMaxPositions       = 1;          // Max Simultaneous Positions on This Symbol
input int                  InpDeviationPoints    = 20;         // Max Slippage Deviation (points)

input group "=== 6. Visual Mode Chart HUD & Diagnostics ==="
input bool                 InpShowHUD            = true;       // Show Live HUD & Sweep Levels in Visual Tester
input bool                 InpVerboseLog         = false;      // Print Detailed Entry / Veto / Exit Logs

//+------------------------------------------------------------------+
//| Global State                                                     |
//+------------------------------------------------------------------+
CTrade   g_trade;

int      g_hEmaFast   = INVALID_HANDLE;
int      g_hEmaSlow   = INVALID_HANDLE;
int      g_hH1Fast    = INVALID_HANDLE;
int      g_hH1Slow    = INVALID_HANDLE;
int      g_hH1Macro   = INVALID_HANDLE;
int      g_hH4Fast    = INVALID_HANDLE;
int      g_hH4Slow    = INVALID_HANDLE;

datetime g_lastBarTime      = 0;
datetime g_lastEntryBarTime = 0;

// Active position metadata (for sweep-level early invalidation & R accounting)
ulong    g_posTicket        = 0;
ulong    g_posId            = 0;
int      g_posSide          = 0;     // +1 BUY, -1 SELL
double   g_posEntryPrice    = 0.0;
double   g_posInitialSl     = 0.0;
double   g_posSweepLevel    = 0.0;
datetime g_posEntryBarTime  = 0;
bool     g_posBeDone        = false;
bool     g_isTester         = false;
bool     g_isOpt            = false;
bool     g_drawVisuals      = false;

// Cumulative tester telemetry
int      g_statTrades       = 0;
int      g_statWins         = 0;
int      g_statLosses       = 0;
int      g_statTpExits      = 0;
int      g_statSlExits      = 0;
int      g_statEarlyExits   = 0;
double   g_statGrossWinR    = 0.0;
double   g_statGrossLossR   = 0.0;
double   g_statNetR         = 0.0;
double   g_statPeakR        = 0.0;
double   g_statMaxDdR       = 0.0;
string   g_lastStatusText   = "INITIALIZED";

// Veto counters
int      g_vetoSpread       = 0;
int      g_vetoWick         = 0;
int      g_vetoEmaZone      = 0;
int      g_vetoColor        = 0;

const string GV_PREFIX = "FC_SWP5_";
const string OBJ_PREF  = "FCSWP_";

//+------------------------------------------------------------------+
//| GlobalVariable Keys (Live persistence across terminal restarts)  |
//+------------------------------------------------------------------+
string GvKey(const string suffix)
{
   return GV_PREFIX + IntegerToString((long)InpMagicNumber) + "_" + _Symbol + "_" + suffix;
}

void SaveActivePosMeta()
{
   if(g_isTester) return;
   GlobalVariableSet(GvKey("TICKET"), (double)g_posTicket);
   GlobalVariableSet(GvKey("POSID"),  (double)g_posId);
   GlobalVariableSet(GvKey("SIDE"),   (double)g_posSide);
   GlobalVariableSet(GvKey("ENTRY"),  g_posEntryPrice);
   GlobalVariableSet(GvKey("INITSL"), g_posInitialSl);
   GlobalVariableSet(GvKey("SWPLVL"), g_posSweepLevel);
   GlobalVariableSet(GvKey("BART"),   (double)g_posEntryBarTime);
   GlobalVariableSet(GvKey("BEDONE"), g_posBeDone ? 1.0 : 0.0);
}

void ClearActivePosMeta()
{
   g_posTicket       = 0;
   g_posId           = 0;
   g_posSide         = 0;
   g_posEntryPrice   = 0.0;
   g_posInitialSl    = 0.0;
   g_posSweepLevel   = 0.0;
   g_posEntryBarTime = 0;
   g_posBeDone       = false;
   if(!g_isTester)
   {
      GlobalVariableDel(GvKey("TICKET"));
      GlobalVariableDel(GvKey("POSID"));
      GlobalVariableDel(GvKey("SIDE"));
      GlobalVariableDel(GvKey("ENTRY"));
      GlobalVariableDel(GvKey("INITSL"));
      GlobalVariableDel(GvKey("SWPLVL"));
      GlobalVariableDel(GvKey("BART"));
      GlobalVariableDel(GvKey("BEDONE"));
   }
}

void LoadActivePosMeta()
{
   if(g_isTester) return;
   if(GlobalVariableCheck(GvKey("TICKET")))
   {
      g_posTicket       = (ulong)GlobalVariableGet(GvKey("TICKET"));
      g_posId           = GlobalVariableCheck(GvKey("POSID")) ? (ulong)GlobalVariableGet(GvKey("POSID")) : g_posTicket;
      g_posSide         = (int)GlobalVariableGet(GvKey("SIDE"));
      g_posEntryPrice   = GlobalVariableGet(GvKey("ENTRY"));
      g_posInitialSl    = GlobalVariableGet(GvKey("INITSL"));
      g_posSweepLevel   = GlobalVariableGet(GvKey("SWPLVL"));
      g_posEntryBarTime = (datetime)GlobalVariableGet(GvKey("BART"));
      g_posBeDone       = (GlobalVariableGet(GvKey("BEDONE")) > 0.5);
   }
}

//+------------------------------------------------------------------+
//| Exact UTC / UK-DST (Europe/London) / US-DST (America/New_York)   |
//+------------------------------------------------------------------+
int DaysInMonth(const int year, const int month)
{
   static const int mdays[12] = {31,28,31,30,31,30,31,31,30,31,30,31};
   if(month < 1 || month > 12) return 30;
   if(month == 2)
   {
      bool leap = ((year % 4 == 0 && year % 100 != 0) || (year % 400 == 0));
      return leap ? 29 : 28;
   }
   return mdays[month - 1];
}

// Day-of-week for a calendar date (0=Sun, 1=Mon, ..., 6=Sat) via Sakamoto algorithm
int DayOfWeekYMD(int y, const int m, const int d)
{
   static const int t[12] = {0, 3, 2, 5, 0, 3, 5, 1, 4, 6, 2, 4};
   if(m < 3) y -= 1;
   return (y + y / 4 - y / 100 + y / 400 + t[m - 1] + d) % 7;
}

int NthSundayOfMonth(const int year, const int month, const int nth)
{
   int firstDow = DayOfWeekYMD(year, month, 1);
   int firstSun = (firstDow == 0) ? 1 : (8 - firstDow);
   return firstSun + 7 * (nth - 1);
}

int LastSundayOfMonth(const int year, const int month)
{
   int dim = DaysInMonth(year, month);
   int lastDow = DayOfWeekYMD(year, month, dim);
   return dim - lastDow;
}

// Exact America/New_York EDT check (2nd Sun Mar 07:00 UTC .. 1st Sun Nov 06:00 UTC)
bool IsUsDstUtc(const datetime utcTime)
{
   MqlDateTime dt;
   TimeToStruct(utcTime, dt);
   MqlDateTime startDt;
   ZeroMemory(startDt);
   startDt.year = dt.year;
   startDt.mon  = 3;
   startDt.day  = NthSundayOfMonth(dt.year, 3, 2);
   startDt.hour = 7;

   MqlDateTime endDt;
   ZeroMemory(endDt);
   endDt.year = dt.year;
   endDt.mon  = 11;
   endDt.day  = NthSundayOfMonth(dt.year, 11, 1);
   endDt.hour = 6;

   datetime tStart = StructToTime(startDt);
   datetime tEnd   = StructToTime(endDt);
   return (utcTime >= tStart && utcTime < tEnd);
}

// Exact Europe/London BST check (Last Sun Mar 01:00 UTC .. Last Sun Oct 01:00 UTC)
bool IsUkDstUtc(const datetime utcTime)
{
   MqlDateTime dt;
   TimeToStruct(utcTime, dt);
   MqlDateTime startDt;
   ZeroMemory(startDt);
   startDt.year = dt.year;
   startDt.mon  = 3;
   startDt.day  = LastSundayOfMonth(dt.year, 3);
   startDt.hour = 1;

   MqlDateTime endDt;
   ZeroMemory(endDt);
   endDt.year = dt.year;
   endDt.mon  = 10;
   endDt.day  = LastSundayOfMonth(dt.year, 10);
   endDt.hour = 1;

   datetime tStart = StructToTime(startDt);
   datetime tEnd   = StructToTime(endDt);
   return (utcTime >= tStart && utcTime < tEnd);
}

datetime ServerToUtc(const datetime serverTime)
{
   if(InpServerUtcMode == SERVER_UTC_ZERO)
      return serverTime;
   if(InpServerUtcMode == SERVER_MANUAL_OFFSET)
      return serverTime - (datetime)(InpManualUtcOffsetHr * 3600);

   // SERVER_NY_CLOSE_AUTO_DST: UTC+2 in US winter, UTC+3 in US summer (standard NY-close broker clock).
   // Check candidate UTC assuming UTC+3 first so the fall-back boundary is exact too.
   datetime candSummer = serverTime - 3 * 3600;
   if(IsUsDstUtc(candSummer))
      return candSummer;
   return serverTime - 2 * 3600;
}

bool InClockMinutes(const int curMin, const int startMin, const int endMin)
{
   if(startMin < endMin)
      return (curMin >= startMin && curMin < endMin);
   return (curMin >= startMin || curMin < endMin);
}

// Classifies active institutional session exactly like lrbot/sessions.py
bool EvaluateSession(const datetime serverTime, string &outSession, string &outBlockReason)
{
   datetime utcTime = ServerToUtc(serverTime);
   MqlDateTime udt;
   TimeToStruct(utcTime, udt);
   int utcMin = udt.hour * 60 + udt.min;

   if(InpBlockRollover && InClockMinutes(utcMin, InpRolloverStartUtcM, InpRolloverEndUtcM))
   {
      outSession     = "ROLLOVER";
      outBlockReason = "rollover_blackout";
      return false;
   }

   int ukOffsetHr = IsUkDstUtc(utcTime) ? 1 : 0;
   int usOffsetHr = IsUsDstUtc(utcTime) ? -4 : -5;

   MqlDateTime ukDt, usDt;
   TimeToStruct(utcTime + (datetime)(ukOffsetHr * 3600), ukDt);
   TimeToStruct(utcTime + (datetime)(usOffsetHr * 3600), usDt);

   int ukMin = ukDt.hour * 60 + ukDt.min;
   int usMin = usDt.hour * 60 + usDt.min;

   bool inLondon = InClockMinutes(ukMin, InpLondonStartMin, InpLondonEndMin);
   bool inNy     = InClockMinutes(usMin, InpNyStartMin, InpNyEndMin);

   if(inLondon && inNy)      outSession = "LDN_NY_OVERLAP";
   else if(inLondon)         outSession = "LONDON";
   else if(inNy)             outSession = "NEW_YORK";
   else if(utcMin < 420)     outSession = "ASIA";
   else                      outSession = "OFF_SESSION";

   if(!InpUseSessionFilter)
   {
      outBlockReason = "";
      return true;
   }

   if(inLondon || inNy)
   {
      outBlockReason = "";
      return true;
   }

   outBlockReason = "outside_trading_session_" + outSession;
   return false;
}

//+------------------------------------------------------------------+
//| Broker Grid, Tick-Snapping, Filling Mode & Sizing Helpers        |
//+------------------------------------------------------------------+
ENUM_ORDER_TYPE_FILLING ResolveFillingMode()
{
   long fm = SymbolInfoInteger(_Symbol, SYMBOL_FILLING_MODE);
   if((fm & SYMBOL_FILLING_IOC) == SYMBOL_FILLING_IOC) return ORDER_FILLING_IOC;
   if((fm & SYMBOL_FILLING_FOK) == SYMBOL_FILLING_FOK) return ORDER_FILLING_FOK;
   return ORDER_FILLING_RETURN;
}

double SnapToTick(const double price, const bool roundUp)
{
   double tick = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(tick <= 0.0) tick = SymbolInfoDouble(_Symbol, SYMBOL_POINT);
   if(tick <= 0.0) return NormalizeDouble(price, _Digits);
   double steps = price / tick;
   double snapped = (roundUp ? MathCeil(steps - 1e-9) : MathFloor(steps + 1e-9)) * tick;
   return NormalizeDouble(snapped, _Digits);
}

double NormalizeLots(const double rawLots)
{
   double vmin  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double vmax  = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double vstep = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   if(vmin <= 0.0 || vstep <= 0.0) return 0.0;
   double clamped = MathMax(vmin, MathMin(vmax, rawLots));
   double steps   = MathFloor((clamped - vmin) / vstep + 1e-9);
   double out     = vmin + steps * vstep;
   out = MathMax(vmin, MathMin(vmax, out));
   return NormalizeDouble(out, 8);
}

double ComputeOrderLots(const int side, const double entryPx, const double slPx)
{
   if(InpSizingMode == SIZE_FIXED_LOTS)
      return NormalizeLots(InpFixedLots);

   double riskMoney = (InpSizingMode == SIZE_RISK_PERCENT)
                      ? (AccountInfoDouble(ACCOUNT_BALANCE) * (InpRiskPercent / 100.0))
                      : InpRiskUsd;
   if(riskMoney <= 0.0) return 0.0;

   // Symbol-agnostic broker valuation via OrderCalcProfit on 1.0 lot!
   ENUM_ORDER_TYPE otype = (side == 1) ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   double lossForOneLot = 0.0;
   if(OrderCalcProfit(otype, _Symbol, 1.0, entryPx, slPx, lossForOneLot) && lossForOneLot < 0.0)
   {
      double perLotRisk = MathAbs(lossForOneLot);
      if(perLotRisk > 0.0)
         return NormalizeLots(riskMoney / perLotRisk);
   }

   // Fallback using tick size & tick value
   double tickSize = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   double tickVal  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tickVal <= 0.0) tickVal = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double dist = MathAbs(entryPx - slPx);
   if(tickSize > 0.0 && tickVal > 0.0 && dist > 0.0)
   {
      double perLotRisk = (dist / tickSize) * tickVal;
      if(perLotRisk > 0.0)
         return NormalizeLots(riskMoney / perLotRisk);
   }
   return NormalizeLots(InpFixedLots);
}

//+------------------------------------------------------------------+
//| Indicator Buffer Helpers (Strictly Closed Bar shift = 1)         |
//+------------------------------------------------------------------+
bool GetBuf1(const int handle, const int shift, double &val)
{
   double buf[1];
   if(CopyBuffer(handle, 0, shift, 1, buf) != 1) return false;
   if(!MathIsValidNumber(buf[0]) || buf[0] == EMPTY_VALUE) return false;
   val = buf[0];
   return true;
}

// Exact Wilder RMA ATR on closed parent bars (matches lrbot v0.5.0 calc_wilder_atr;
// MT5's built-in iATR uses SMA of True Range rather than Wilder smoothing).
bool CalcWilderAtrClosed(const int period, double &outAtr)
{
   outAtr = 0.0;
   if(period < 2) return false;
   int avail = Bars(_Symbol, _Period) - 1;
   if(avail < period + 2) return false;

   int want = MathMin(avail, MathMax(220, period * 15));
   MqlRates r[];
   ArraySetAsSeries(r, false); // Chronological: r[0] = oldest, r[copied-1] = bar[1]
   int copied = CopyRates(_Symbol, _Period, 1, want, r);
   if(copied < period + 2) return false;

   double trSum = 0.0;
   for(int i = 1; i <= period; ++i)
   {
      double prevC = r[i - 1].close;
      double tr = MathMax(r[i].high - r[i].low,
                          MathMax(MathAbs(r[i].high - prevC), MathAbs(r[i].low - prevC)));
      trSum += tr;
   }
   double atr = trSum / (double)period;

   for(int i = period + 1; i < copied; ++i)
   {
      double prevC = r[i - 1].close;
      double tr = MathMax(r[i].high - r[i].low,
                          MathMax(MathAbs(r[i].high - prevC), MathAbs(r[i].low - prevC)));
      atr = (atr * (double)(period - 1) + tr) / (double)period;
   }
   if(!MathIsValidNumber(atr) || atr <= 0.0) return false;
   outAtr = atr;
   return true;
}

int GetH1Bias()
{
   if(!InpRequireH1Align) return 0;
   double ef = 0.0, es = 0.0, em = 0.0;
   if(!GetBuf1(g_hH1Fast,  1, ef)) return 0;
   if(!GetBuf1(g_hH1Slow,  1, es)) return 0;
   if(!GetBuf1(g_hH1Macro, 1, em)) return 0;
   if(ef > es && es > em) return  1;
   if(ef < es && es < em) return -1;
   return 0;
}

int GetH4Bias()
{
   if(!InpRequireH4Align) return 0;
   double ef = 0.0, es = 0.0;
   if(!GetBuf1(g_hH4Fast, 1, ef)) return 0;
   if(!GetBuf1(g_hH4Slow, 1, es)) return 0;
   if(ef > es) return  1;
   if(ef < es) return -1;
   return 0;
}

//+------------------------------------------------------------------+
//| Owned Position Inspection & Closed-Trade R Accounting            |
//+------------------------------------------------------------------+
int CountOwnedPositions(ulong &firstTicket)
{
   int count = 0;
   firstTicket = 0;
   int total = PositionsTotal();
   for(int i = total - 1; i >= 0; --i)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || !PositionSelectByTicket(tk)) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if((ulong)PositionGetInteger(POSITION_MAGIC) != InpMagicNumber) continue;
      if(firstTicket == 0) firstTicket = tk;
      count++;
   }
   return count;
}

void RecordClosedTradeStats(const double exitPx, const string exitTag)
{
   double risk = MathAbs(g_posEntryPrice - g_posInitialSl);
   if(risk <= 0.0 || g_posSide == 0) return;
   double pnlPx = (g_posSide == 1) ? (exitPx - g_posEntryPrice) : (g_posEntryPrice - exitPx);
   double rVal  = pnlPx / risk;

   g_statTrades++;
   g_statNetR += rVal;
   if(rVal > 0.0)
   {
      g_statWins++;
      g_statGrossWinR += rVal;
   }
   else if(rVal < 0.0)
   {
      g_statLosses++;
      g_statGrossLossR += MathAbs(rVal);
   }

   if(exitTag == "TP")         g_statTpExits++;
   else if(exitTag == "SL")    g_statSlExits++;
   else if(exitTag == "EARLY") g_statEarlyExits++;

   if(g_statNetR > g_statPeakR) g_statPeakR = g_statNetR;
   double dd = g_statPeakR - g_statNetR;
   if(dd > g_statMaxDdR) g_statMaxDdR = dd;

   if(InpVerboseLog)
   {
      PrintFormat("[EXIT %s] %s side=%s entry=%.5f exit=%.5f R=%+.3f NetR=%+.2f",
                  exitTag, _Symbol, (g_posSide == 1 ? "BUY" : "SELL"),
                  g_posEntryPrice, exitPx, rVal, g_statNetR);
   }
}

void ReconcileBrokerClose()
{
   ulong activeTk = 0;
   int cnt = CountOwnedPositions(activeTk);

   if(cnt == 0 && g_posTicket != 0)
   {
      // Position was closed by broker SL or TP — inspect history deal for exact close price
      double exitPx = g_posEntryPrice;
      string tag = "SL";
      if(HistorySelect(g_posEntryBarTime - 3600, TimeCurrent() + 60))
      {
         int dTotal = HistoryDealsTotal();
         for(int i = dTotal - 1; i >= 0; --i)
         {
            ulong dtk = HistoryDealGetTicket(i);
            if(dtk == 0) continue;
            ulong pid = (ulong)HistoryDealGetInteger(dtk, DEAL_POSITION_ID);
            if(pid != g_posId && pid != g_posTicket) continue;
            long dEntry = HistoryDealGetInteger(dtk, DEAL_ENTRY);
            if(dEntry == DEAL_ENTRY_OUT || dEntry == DEAL_ENTRY_OUT_BY)
            {
               exitPx = HistoryDealGetDouble(dtk, DEAL_PRICE);
               long reason = HistoryDealGetInteger(dtk, DEAL_REASON);
               if(reason == DEAL_REASON_TP) tag = "TP";
               else if(reason == DEAL_REASON_SL) tag = "SL";
               else tag = "OTHER";
               break;
            }
         }
      }
      RecordClosedTradeStats(exitPx, tag);
      ClearActivePosMeta();
   }
   else if(cnt > 0 && g_posTicket == 0 && PositionSelectByTicket(activeTk))
   {
      // Adopt orphaned position (e.g. after terminal restart)
      g_posTicket       = activeTk;
      g_posId           = (ulong)PositionGetInteger(POSITION_IDENTIFIER);
      g_posSide         = (PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY) ? 1 : -1;
      g_posEntryPrice   = PositionGetDouble(POSITION_PRICE_OPEN);
      g_posInitialSl    = PositionGetDouble(POSITION_SL);
      g_posEntryBarTime = (datetime)PositionGetInteger(POSITION_TIME);
      g_posSweepLevel   = 0.0;
      g_posBeDone       = false;
   }
}

//+------------------------------------------------------------------+
//| Visual Mode Drawings & HUD                                       |
//+------------------------------------------------------------------+
void DrawSweepMarker(const datetime barTime, const double sweepLvl, const double wickExt, const int side)
{
   if(!g_drawVisuals) return;
   int pSec = PeriodSeconds(_Period);
   string tag = IntegerToString((long)barTime);
   string lnName = OBJ_PREF + "LVL_" + tag;
   ObjectCreate(0, lnName, OBJ_TREND, 0, barTime - (datetime)(pSec * InpSweepLookback), sweepLvl, barTime + (datetime)(pSec * 4), sweepLvl);
   ObjectSetInteger(0, lnName, OBJPROP_COLOR, (side == 1) ? clrDodgerBlue : clrTomato);
   ObjectSetInteger(0, lnName, OBJPROP_STYLE, STYLE_DOT);
   ObjectSetInteger(0, lnName, OBJPROP_WIDTH, 1);
   ObjectSetInteger(0, lnName, OBJPROP_RAY_RIGHT, false);
   ObjectSetInteger(0, lnName, OBJPROP_SELECTABLE, false);

   string arName = OBJ_PREF + "ARW_" + tag;
   ObjectCreate(0, arName, (side == 1) ? OBJ_ARROW_BUY : OBJ_ARROW_SELL, 0, barTime, wickExt);
   ObjectSetInteger(0, arName, OBJPROP_COLOR, (side == 1) ? clrLime : clrOrangeRed);
   ObjectSetInteger(0, arName, OBJPROP_WIDTH, 2);
   ObjectSetInteger(0, arName, OBJPROP_SELECTABLE, false);
}

void UpdateHud(const string sessName, const int h1Dir, const int h4Dir, const double atr1, const double spread)
{
   if(!g_drawVisuals) return;
   double pf = (g_statGrossLossR > 1e-9) ? (g_statGrossWinR / g_statGrossLossR) : (g_statGrossWinR > 0.0 ? 99.0 : 0.0);
   double wr = (g_statTrades > 0) ? (100.0 * g_statWins / g_statTrades) : 0.0;
   double spAtr = (atr1 > 0.0) ? (spread / atr1) : 0.0;
   string h1s = (h1Dir == 1) ? "BULL" : ((h1Dir == -1) ? "BEAR" : "FLAT");
   string h4s = (h4Dir == 1) ? "BULL" : ((h4Dir == -1) ? "BEAR" : "FLAT");

   string posTxt = "FLAT";
   if(g_posTicket != 0)
   {
      posTxt = StringFormat("%s | SweepLvl=%s | InitSL=%s",
                            (g_posSide == 1 ? "LONG" : "SHORT"),
                            DoubleToString(g_posSweepLevel, _Digits),
                            DoubleToString(g_posInitialSl, _Digits));
   }

   string txt = StringFormat(
      "=== FC Sweep+EMA Reaction (lrbot v0.5.0 Parity) ===\n"
      "Symbol: %s (%s) | Session: %s\n"
      "HTF Order Flow: H1=%s | H4=%s | Spread/ATR: %.3f (max %.2f)\n"
      "Position: %s\n"
      "Stats: Trades=%d | WR=%.1f%% | PF=%.2f | Net=%+.2fR | MaxDD=%.2fR\n"
      "Exits: TP=%d | SL=%d | EarlySweepCut=%d\n"
      "Status: %s",
      _Symbol, EnumToString(_Period), sessName,
      h1s, h4s, spAtr, InpMaxSpreadAtr,
      posTxt,
      g_statTrades, wr, pf, g_statNetR, g_statMaxDdR,
      g_statTpExits, g_statSlExits, g_statEarlyExits,
      g_lastStatusText
   );
   Comment(txt);
}

//+------------------------------------------------------------------+
//| Active Position Protection (Early Sweep-Failure + Optional BE)   |
//+------------------------------------------------------------------+
void CheckIntrabarBreakeven(const MqlTick &tick)
{
   if(InpBreakevenRR <= 0.0 || g_posTicket == 0 || g_posBeDone) return;
   if(!PositionSelectByTicket(g_posTicket)) return;

   double risk = MathAbs(g_posEntryPrice - g_posInitialSl);
   if(risk <= 0.0) return;
   double mark = (g_posSide == 1) ? tick.bid : tick.ask;
   double fav  = (g_posSide == 1) ? (mark - g_posEntryPrice) : (g_posEntryPrice - mark);
   if(fav < InpBreakevenRR * risk) return;

   double spread = MathMax(0.0, tick.ask - tick.bid);
   double rawBe  = (g_posSide == 1) ? (g_posEntryPrice + 0.1 * spread) : (g_posEntryPrice - 0.1 * spread);
   double newSl  = SnapToTick(rawBe, (g_posSide == -1));
   double curSl  = PositionGetDouble(POSITION_SL);
   double curTp  = PositionGetDouble(POSITION_TP);

   bool tighter = (g_posSide == 1) ? (newSl > curSl) : (curSl <= 0.0 || newSl < curSl);
   if(!tighter) return;

   if(g_trade.PositionModify(g_posTicket, newSl, curTp))
   {
      g_posBeDone = true;
      SaveActivePosMeta();
      g_lastStatusText = "SL_MOVED_BREAKEVEN";
   }
}

void CheckClosedBarSweepInvalidation(const MqlRates &bar1, const double atr1, const MqlTick &tick)
{
   if(!InpEarlyExitSweepFail || g_posTicket == 0 || g_posSweepLevel <= 0.0) return;
   if(bar1.time < g_posEntryBarTime) return; // Only evaluate completed bars AFTER entry!
   if(!PositionSelectByTicket(g_posTicket)) return;

   double buf = InpSweepFailBufAtr * atr1;
   bool failed = false;
   if(g_posSide == 1 && bar1.close < g_posSweepLevel - buf) failed = true;
   if(g_posSide == -1 && bar1.close > g_posSweepLevel + buf) failed = true;
   if(!failed) return;

   double estExit = (g_posSide == 1) ? tick.bid : tick.ask;
   if(g_trade.PositionClose(g_posTicket))
   {
      double fillPx = g_trade.ResultPrice();
      if(fillPx <= 0.0) fillPx = estExit;
      RecordClosedTradeStats(fillPx, "EARLY");
      ClearActivePosMeta();
      g_lastStatusText = "EARLY_EXIT_SWEEP_INVALIDATED";
   }
}

//+------------------------------------------------------------------+
//| Tight Sweep-Wick SL & Realistic TP Order Execution               |
//+------------------------------------------------------------------+
bool ExecuteSweepEntry(const int side, const double sweepExtreme, const double sweepLevel,
                       const double atr1, const MqlTick &tick, const datetime bar0Time, const datetime bar1Time)
{
   double bid    = tick.bid;
   double ask    = tick.ask;
   double spread = ask - bid;
   if(bid <= 0.0 || ask <= 0.0 || spread < 0.0) return false;

   double entry = (side == 1) ? ask : bid;

   // Tight structural invalidation right past the sweep wick tip, bounded to [MinSl, MaxSl] ATR!
   double rawDist = ((side == 1) ? (bid - sweepExtreme) : (sweepExtreme - bid)) + InpSlBufferAtr * atr1;
   double minDist = InpMinSlAtr * atr1;
   double maxDist = MathMax(minDist, InpMaxSlAtr * atr1);
   double slDist  = MathMax(minDist, MathMin(maxDist, rawDist));

   // Exact spread translation: BUY SL triggers on Bid; SELL SL triggers on Ask (+spread once!)
   double rawChartSl = (side == 1) ? (bid - slDist) : (bid + slDist);
   double sl = (side == 1)
               ? SnapToTick(rawChartSl, false)
               : SnapToTick(rawChartSl + spread, true);

   // Enforce broker minimum stops/freeze distance
   double point     = SymbolInfoDouble(_Symbol, SYMBOL_POINT);
   double tickSz    = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   long stopsLvl    = MathMax(SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL),
                              SymbolInfoInteger(_Symbol, SYMBOL_TRADE_FREEZE_LEVEL));
   double minGap    = MathMax((double)stopsLvl * point, tickSz);

   if(side == 1 && (bid - sl) < minGap) sl = SnapToTick(bid - minGap, false);
   if(side == -1 && (sl - ask) < minGap) sl = SnapToTick(ask + minGap, true);
   if((side == 1 && sl >= entry) || (side == -1 && sl <= entry) || sl <= 0.0) return false;

   double effRisk = MathAbs(entry - sl);
   double rawTp   = (side == 1) ? (entry + effRisk * InpTpRR) : (entry - effRisk * InpTpRR);
   double tp      = SnapToTick(rawTp, (side == 1));

   if(side == 1 && (tp - ask) < minGap) tp = SnapToTick(ask + minGap, true);
   if(side == -1 && (bid - tp) < minGap) tp = SnapToTick(bid - minGap, false);
   if((side == 1 && tp <= entry) || (side == -1 && tp >= entry) || tp <= 0.0) return false;

   double lots = ComputeOrderLots(side, entry, sl);
   if(lots <= 0.0) return false;

   string comment = "LR5_SWEEP_EMA";
   bool ok = (side == 1)
             ? g_trade.Buy(lots, _Symbol, 0.0, sl, tp, comment)
             : g_trade.Sell(lots, _Symbol, 0.0, sl, tp, comment);

   if(!ok || g_trade.ResultRetcode() != TRADE_RETCODE_DONE)
   {
      if(InpVerboseLog)
         PrintFormat("[ORDER REJECTED] %s side=%s retcode=%u (%s)",
                     _Symbol, (side == 1 ? "BUY" : "SELL"), g_trade.ResultRetcode(), g_trade.ResultRetcodeDescription());
      return false;
   }

   // Locate the newly opened position ticket cleanly (works on both Hedging & Netting accounts!)
   ulong tk = 0;
   if(CountOwnedPositions(tk) > 0 && PositionSelectByTicket(tk))
   {
      g_posTicket       = tk;
      g_posId           = (ulong)PositionGetInteger(POSITION_IDENTIFIER);
      g_posSide         = side;
      g_posEntryPrice   = PositionGetDouble(POSITION_PRICE_OPEN);
      g_posInitialSl    = sl;
      g_posSweepLevel   = sweepLevel;
      g_posEntryBarTime = bar0Time;
      g_posBeDone       = false;
      SaveActivePosMeta();
   }

   g_lastEntryBarTime = bar0Time;
   g_lastStatusText   = (side == 1) ? "ENTERED_BUY_SWEEP_EMA" : "ENTERED_SELL_SWEEP_EMA";
   DrawSweepMarker(bar1Time, sweepLevel, sweepExtreme, side);

   if(InpVerboseLog)
   {
      PrintFormat("[ENTER %s] %s lots=%.2f entry=%.5f sl=%.5f (%.2f ATR) tp=%.5f (%.2fR) sweepLvl=%.5f",
                  (side == 1 ? "BUY" : "SELL"), _Symbol, lots,
                  g_posEntryPrice, sl, effRisk / atr1, tp, MathAbs(tp - g_posEntryPrice) / effRisk, sweepLevel);
   }
   return true;
}

//+------------------------------------------------------------------+
//| Expert Initialization                                            |
//+------------------------------------------------------------------+
int OnInit()
{
   if(InpEmaFast < 2 || InpEmaSlow <= InpEmaFast || InpEmaMacro <= InpEmaSlow)
   {
      Print("Invalid EMA periods: require 2 <= InpEmaFast < InpEmaSlow < InpEmaMacro.");
      return INIT_PARAMETERS_INCORRECT;
   }
   if(InpMinSlAtr > InpMaxSlAtr || InpMinSlAtr <= 0.0 || InpTpRR <= 0.0 || InpSweepLookback < 3)
   {
      Print("Invalid SL/TP/Sweep parameters.");
      return INIT_PARAMETERS_INCORRECT;
   }

   g_isTester    = (bool)MQLInfoInteger(MQL_TESTER);
   g_isOpt       = (bool)MQLInfoInteger(MQL_OPTIMIZATION);
   g_drawVisuals = InpShowHUD && !g_isOpt && (!g_isTester || (bool)MQLInfoInteger(MQL_VISUAL_MODE));

   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetDeviationInPoints(InpDeviationPoints);
   g_trade.SetTypeFilling(ResolveFillingMode());

   // Parent timeframe handles (Wilder ATR is computed directly in CalcWilderAtrClosed)
   g_hEmaFast = iMA(_Symbol, _Period, InpEmaFast, 0, MODE_EMA, PRICE_CLOSE);
   g_hEmaSlow = iMA(_Symbol, _Period, InpEmaSlow, 0, MODE_EMA, PRICE_CLOSE);

   // Higher-timeframe handles (H1 & H4)
   g_hH1Fast  = iMA(_Symbol, PERIOD_H1, InpEmaFast,  0, MODE_EMA, PRICE_CLOSE);
   g_hH1Slow  = iMA(_Symbol, PERIOD_H1, InpEmaSlow,  0, MODE_EMA, PRICE_CLOSE);
   g_hH1Macro = iMA(_Symbol, PERIOD_H1, InpEmaMacro, 0, MODE_EMA, PRICE_CLOSE);
   g_hH4Fast  = iMA(_Symbol, PERIOD_H4, InpEmaFast,  0, MODE_EMA, PRICE_CLOSE);
   g_hH4Slow  = iMA(_Symbol, PERIOD_H4, InpEmaSlow,  0, MODE_EMA, PRICE_CLOSE);

   if(g_hEmaFast == INVALID_HANDLE || g_hEmaSlow == INVALID_HANDLE ||
      g_hH1Fast  == INVALID_HANDLE || g_hH1Slow  == INVALID_HANDLE || g_hH1Macro == INVALID_HANDLE ||
      g_hH4Fast  == INVALID_HANDLE || g_hH4Slow  == INVALID_HANDLE)
   {
      Print("Failed to create indicator handles. Error=", GetLastError());
      return INIT_FAILED;
   }

   // Reset stats cleanly on every tester pass; restore live metadata on live charts
   g_lastBarTime      = 0;
   g_lastEntryBarTime = 0;
   g_statTrades       = 0;
   g_statWins         = 0;
   g_statLosses       = 0;
   g_statTpExits      = 0;
   g_statSlExits      = 0;
   g_statEarlyExits   = 0;
   g_statGrossWinR    = 0.0;
   g_statGrossLossR   = 0.0;
   g_statNetR         = 0.0;
   g_statPeakR        = 0.0;
   g_statMaxDdR       = 0.0;
   g_vetoSpread       = 0;
   g_vetoWick         = 0;
   g_vetoEmaZone      = 0;
   g_vetoColor        = 0;

   if(g_isTester)
      ClearActivePosMeta();
   else
      LoadActivePosMeta();

   return INIT_SUCCEEDED;
}

//+------------------------------------------------------------------+
//| Expert Deinitialization                                          |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   if(g_hEmaFast != INVALID_HANDLE) IndicatorRelease(g_hEmaFast);
   if(g_hEmaSlow != INVALID_HANDLE) IndicatorRelease(g_hEmaSlow);
   if(g_hH1Fast  != INVALID_HANDLE) IndicatorRelease(g_hH1Fast);
   if(g_hH1Slow  != INVALID_HANDLE) IndicatorRelease(g_hH1Slow);
   if(g_hH1Macro != INVALID_HANDLE) IndicatorRelease(g_hH1Macro);
   if(g_hH4Fast  != INVALID_HANDLE) IndicatorRelease(g_hH4Fast);
   if(g_hH4Slow  != INVALID_HANDLE) IndicatorRelease(g_hH4Slow);

   if(g_drawVisuals)
   {
      ObjectsDeleteAll(0, OBJ_PREF);
      Comment("");
   }

   if(g_isTester && !g_isOpt)
   {
      double pf = (g_statGrossLossR > 1e-9) ? (g_statGrossWinR / g_statGrossLossR) : 0.0;
      double wr = (g_statTrades > 0) ? (100.0 * g_statWins / g_statTrades) : 0.0;
      double expR = (g_statTrades > 0) ? (g_statNetR / g_statTrades) : 0.0;
      PrintFormat("=== FC_SweepLineReaction_Tester SUMMARY (%s %s) ===", _Symbol, EnumToString(_Period));
      PrintFormat("Trades=%d | Wins=%d | Losses=%d | WR=%.1f%% | PF=%.3f | NetR=%+.2fR | Exp=%+.4fR | MaxDD=%.2fR",
                  g_statTrades, g_statWins, g_statLosses, wr, pf, g_statNetR, expR, g_statMaxDdR);
      PrintFormat("Exits: TP=%d | SL=%d | EarlySweepInvalidation=%d",
                  g_statTpExits, g_statSlExits, g_statEarlyExits);
      PrintFormat("Vetoes: Spread/ATR=%d | SmallWick=%d | OutsideEmaZone=%d | WrongColor=%d",
                  g_vetoSpread, g_vetoWick, g_vetoEmaZone, g_vetoColor);
   }
}

//+------------------------------------------------------------------+
//| Custom Strategy Tester Optimization Metric                       |
//+------------------------------------------------------------------+
double OnTester()
{
   if(g_statTrades < 15 || g_statGrossLossR <= 1e-9) return 0.0;
   double pf = g_statGrossWinR / g_statGrossLossR;
   return (pf - 1.0) * MathSqrt((double)g_statTrades);
}

//+------------------------------------------------------------------+
//| Main Tick Handler (Causal Parent-Close Entry + Intrabar Guard)   |
//+------------------------------------------------------------------+
void OnTick()
{
   MqlTick tick;
   if(!SymbolInfoTick(_Symbol, tick)) return;

   // 1. Always reconcile broker SL/TP fills & optional intrabar BE on every tick
   ReconcileBrokerClose();
   CheckIntrabarBreakeven(tick);

   // 2. Strategy logic evaluates strictly ONCE when a new parent bar opens
   //    (meaning bar[1] has JUST closed — zero intrabar look-ahead!)
   datetime bar0Time = iTime(_Symbol, _Period, 0);
   if(bar0Time == 0 || bar0Time == g_lastBarTime) return;
   g_lastBarTime = bar0Time;

   // Ensure sufficient bar history across parent, H1, and H4
   int needBars = MathMax(65, InpSweepLookback + 3);
   if(Bars(_Symbol, _Period) < needBars) return;
   if(InpRequireH1Align && Bars(_Symbol, PERIOD_H1) < InpEmaMacro + 5) return;
   if(InpRequireH4Align && Bars(_Symbol, PERIOD_H4) < InpEmaSlow + 5) return;

   // Load closed parent bars [1 .. InpSweepLookback + 1]
   MqlRates rates[];
   ArraySetAsSeries(rates, true);
   int copied = CopyRates(_Symbol, _Period, 1, InpSweepLookback + 1, rates);
   if(copied < InpSweepLookback + 1) return;
   // rates[0] is bar[1] (just closed); rates[1..InpSweepLookback] are prior lookback bars!
   MqlRates bar1 = rates[0];

   double ef1 = 0.0, es1 = 0.0, atr1 = 0.0;
   if(!GetBuf1(g_hEmaFast, 1, ef1)) return;
   if(!GetBuf1(g_hEmaSlow, 1, es1)) return;
   if(!CalcWilderAtrClosed(InpAtrPeriod, atr1) || atr1 <= 0.0) return;

   // 3. ACTIVE PROTECTION FIRST (always runs even outside entry sessions!)
   CheckClosedBarSweepInvalidation(bar1, atr1, tick);

   // Gather session & HTF alignment for HUD and gating
   string sessName = "", sessBlock = "";
   bool sessOk = EvaluateSession(bar0Time, sessName, sessBlock);
   int h1Dir = GetH1Bias();
   int h4Dir = GetH4Bias();
   double spread = MathMax(0.0, tick.ask - tick.bid);

   // Check existing positions on this symbol
   ulong existingTk = 0;
   if(CountOwnedPositions(existingTk) >= InpMaxPositions)
   {
      g_lastStatusText = "POSITION_OPEN";
      UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
      return;
   }

   // 4. Session & Blackout Gate
   if(!sessOk)
   {
      g_lastStatusText = sessBlock;
      UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
      return;
   }

   // 5. Cooldown Guard (in parent bars)
   int pSec = PeriodSeconds(_Period);
   if(g_lastEntryBarTime > 0 && InpCooldownBars > 0 && pSec > 0)
   {
      long barsSince = (long)(bar0Time - g_lastEntryBarTime) / (long)pSec;
      if(barsSince < InpCooldownBars)
      {
         g_lastStatusText = "COOLDOWN_ACTIVE";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
   }

   // 6. Symbol-Agnostic Spread-to-ATR Efficiency Guard
   if(spread > InpMaxSpreadAtr * atr1 || (InpMaxSpreadPrice > 0.0 && spread > InpMaxSpreadPrice))
   {
      g_vetoSpread++;
      g_lastStatusText = "VETO_SPREAD_TO_ATR_WIDE";
      UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
      return;
   }

   // 7. Higher-Timeframe Order Flow Gate (H1 EMA 9/21/50 + optional H4 EMA 9/21)
   int tradeDir = 0;
   if(InpRequireH1Align)
   {
      if(h1Dir == 0)
      {
         g_lastStatusText = "WAIT_H1_TREND";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      if(InpRequireH4Align && h4Dir != h1Dir)
      {
         g_lastStatusText = "WAIT_H4_ALIGN";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      tradeDir = h1Dir;
   }
   else if(InpRequireH4Align)
   {
      if(h4Dir == 0)
      {
         g_lastStatusText = "WAIT_H4_TREND";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      tradeDir = h4Dir;
   }
   else
   {
      tradeDir = (ef1 > es1) ? 1 : ((ef1 < es1) ? -1 : 0);
      if(tradeDir == 0) return;
   }

   // 8. Pullback Liquidity Sweep + Rejection Wick + EMA 9/21 Dynamic Zone Check
   double rng = bar1.high - bar1.low;
   if(rng < InpMinRangeAtr * atr1 || rng <= 0.0)
   {
      g_lastStatusText = "WAIT_SWEEP_RANGE";
      UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
      return;
   }

   double sweepExtreme = 0.0;
   double sweepLevel   = 0.0;

   if(tradeDir == 1)
   {
      double poolLow = rates[1].low;
      for(int k = 2; k <= InpSweepLookback; ++k)
         if(rates[k].low < poolLow) poolLow = rates[k].low;

      if(!(bar1.low < poolLow && bar1.close > poolLow))
      {
         g_lastStatusText = "SCANNING_BULL_SWEEP";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }

      double lowerWickRatio = (MathMin(bar1.open, bar1.close) - bar1.low) / rng;
      if(lowerWickRatio < InpMinWickRatio)
      {
         g_vetoWick++;
         g_lastStatusText = "VETO_SMALL_LOWER_WICK";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      if(InpRequireTrendColor && bar1.close <= bar1.open)
      {
         g_vetoColor++;
         g_lastStatusText = "VETO_NOT_BULL_CLOSE";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      if(InpRequireEmaZone &&
         !(bar1.low <= ef1 + InpEma9TolAtr * atr1 && bar1.close > es1 - InpEma21CloseTolAtr * atr1))
      {
         g_vetoEmaZone++;
         g_lastStatusText = "VETO_OUTSIDE_EMA_ZONE";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      sweepExtreme = bar1.low;
      sweepLevel   = poolLow;
   }
   else
   {
      double poolHigh = rates[1].high;
      for(int k = 2; k <= InpSweepLookback; ++k)
         if(rates[k].high > poolHigh) poolHigh = rates[k].high;

      if(!(bar1.high > poolHigh && bar1.close < poolHigh))
      {
         g_lastStatusText = "SCANNING_BEAR_SWEEP";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }

      double upperWickRatio = (bar1.high - MathMax(bar1.open, bar1.close)) / rng;
      if(upperWickRatio < InpMinWickRatio)
      {
         g_vetoWick++;
         g_lastStatusText = "VETO_SMALL_UPPER_WICK";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      if(InpRequireTrendColor && bar1.close >= bar1.open)
      {
         g_vetoColor++;
         g_lastStatusText = "VETO_NOT_BEAR_CLOSE";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      if(InpRequireEmaZone &&
         !(bar1.high >= ef1 - InpEma9TolAtr * atr1 && bar1.close < es1 + InpEma21CloseTolAtr * atr1))
      {
         g_vetoEmaZone++;
         g_lastStatusText = "VETO_OUTSIDE_EMA_ZONE";
         UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
         return;
      }
      sweepExtreme = bar1.high;
      sweepLevel   = poolHigh;
   }

   // 9. All conditions aligned — fire market order with tight sweep-wick SL & 1.75R TP!
   ExecuteSweepEntry(tradeDir, sweepExtreme, sweepLevel, atr1, tick, bar0Time, bar1.time);
   UpdateHud(sessName, h1Dir, h4Dir, atr1, spread);
}
//+------------------------------------------------------------------+
