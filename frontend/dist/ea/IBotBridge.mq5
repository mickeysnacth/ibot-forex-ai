//+------------------------------------------------------------------+
//| IBotBridge.mq5                                                   |
//| iBOT FOREX AI - free MetaTrader 5 bridge Expert Advisor          |
//|                                                                  |
//| HOW IT WORKS                                                     |
//|   The EA polls the iBOT backend (POST /api/ea/poll) and reports  |
//|   account state, quotes for the requested symbols, open          |
//|   positions and command results. The backend answers with        |
//|   commands (open / close) produced by the iBOT trading engine    |
//|   after its own risk checks and live-trading arming gates.       |
//|   All decisions stay on the iBOT server; the EA only executes.   |
//|                                                                  |
//| SETUP (MetaTrader 5)                                             |
//|   1. In iBOT: Broker tab -> EA bridge -> create/copy the bridge  |
//|      key and note the Server URL shown there.                    |
//|   2. Copy this file to MQL5\Experts\ and compile it in MetaEditor|
//|   3. Tools -> Options -> Expert Advisors -> tick "Allow WebRequest|
//|      for listed URL" and add the iBOT Server URL exactly         |
//|      (e.g. http://192.168.1.10:8000).                            |
//|   4. Attach the EA to any chart, enable "Allow Algo Trading",    |
//|      paste InpBridgeKey and InpServerUrl into the inputs.        |
//|   5. Turn AutoTrading ON in the terminal toolbar.                |
//+------------------------------------------------------------------+
#property copyright "iBOT FOREX AI"
#property link      ""
#property version   "1.00"
#property description "iBOT FOREX AI - MetaTrader 5 polling bridge"

input string InpServerUrl     = "http://127.0.0.1:8000"; // iBOT server URL (no trailing slash)
input string InpBridgeKey     = "";                       // Bridge key (iBOT: Broker tab -> EA bridge)
input int    InpPollMs        = 1000;                     // Poll interval in milliseconds (>= 500)
input int    InpMagic         = 260101;                   // Magic number for orders placed by the EA
input int    InpSlippage      = 20;                       // Max deviation/slippage (points)
input bool   InpEnableTrading = true;                     // Allow the EA to open and close orders
input string InpSymbols       = "";                       // Extra symbols to stream quotes for (comma separated)
input bool   InpVerboseLog    = false;                    // Log every poll response (debug)

#define EA_VERSION "1.0"

string g_track[];            // broker symbols requested by the backend
string g_resultsJson = "";   // pending command results (comma separated JSON objects)
uint   g_lastPoll = 0;
bool   g_keyWarned = false;
bool   g_webWarned = false;

//+------------------------------------------------------------------+
//| Minimal JSON helpers (payload/response format is controlled by   |
//| the iBOT backend, so this small reader is sufficient)            |
//+------------------------------------------------------------------+
int FindField(string json, string key)
{
   string pat = "\"" + key + "\"";
   int n = StringLen(json);
   int from = 0;
   while(from < n)
   {
      int p = StringFind(json, pat, from);
      if(p < 0)
         return -1;
      int i = p + StringLen(pat);
      while(i < n)
      {
         string c = StringSubstr(json, i, 1);
         if(c == " " || c == "\t" || c == "\r" || c == "\n")
            i++;
         else
            break;
      }
      if(i < n && StringSubstr(json, i, 1) == ":")
      {
         i++;
         while(i < n)
         {
            string c2 = StringSubstr(json, i, 1);
            if(c2 == " " || c2 == "\t" || c2 == "\r" || c2 == "\n")
               i++;
            else
               break;
         }
         return i;
      }
      from = p + StringLen(pat);
   }
   return -1;
}

string ExtractString(string json, string key)
{
   int i = FindField(json, key);
   int n = StringLen(json);
   if(i < 0 || i >= n || StringGetCharacter(json, i) != '"')
      return "";
   string out = "";
   for(int j = i + 1; j < n; j++)
   {
      ushort c = StringGetCharacter(json, j);
      if(c == '\\')
      {
         j++;
         if(j < n)
            out += StringSubstr(json, j, 1);
         continue;
      }
      if(c == '"')
         break;
      out += StringSubstr(json, j, 1);
   }
   return out;
}

double ExtractNumber(string json, string key, double def)
{
   int i = FindField(json, key);
   int n = StringLen(json);
   if(i < 0 || i >= n)
      return def;
   ushort c0 = StringGetCharacter(json, i);
   if((c0 < '0' || c0 > '9') && c0 != '-' && c0 != '+' && c0 != '.')
      return def; // null / string / bool
   string num = "";
   for(int j = i; j < n; j++)
   {
      ushort c = StringGetCharacter(json, j);
      if((c >= '0' && c <= '9') || c == '-' || c == '+' || c == '.' || c == 'e' || c == 'E')
         num += StringSubstr(json, j, 1);
      else
         break;
   }
   if(StringLen(num) == 0)
      return def;
   return StringToDouble(num);
}

bool ExtractArrayRaw(string json, string key, string &out)
{
   int i = FindField(json, key);
   int n = StringLen(json);
   if(i < 0 || i >= n || StringGetCharacter(json, i) != '[')
      return false;
   int start = i + 1;
   int depth = 1;
   bool inStr = false;
   for(int j = start; j < n; j++)
   {
      ushort c = StringGetCharacter(json, j);
      if(inStr)
      {
         if(c == '\\')
         {
            j++;
            continue;
         }
         if(c == '"')
            inStr = false;
         continue;
      }
      if(c == '"')
      {
         inStr = true;
         continue;
      }
      if(c == '[')
         depth++;
      else if(c == ']')
      {
         depth--;
         if(depth == 0)
         {
            out = StringSubstr(json, start, j - start);
            return true;
         }
      }
   }
   return false;
}

int ExtractObjectArray(string json, string key, string &items[])
{
   ArrayResize(items, 0);
   string raw;
   if(!ExtractArrayRaw(json, key, raw))
      return 0;
   int n = StringLen(raw);
   int depth = 0;
   bool inStr = false;
   int start = -1;
   for(int j = 0; j < n; j++)
   {
      ushort c = StringGetCharacter(raw, j);
      if(inStr)
      {
         if(c == '\\')
         {
            j++;
            continue;
         }
         if(c == '"')
            inStr = false;
         continue;
      }
      if(c == '"')
      {
         inStr = true;
         continue;
      }
      if(c == '{')
      {
         if(depth == 0)
            start = j + 1;
         depth++;
      }
      else if(c == '}')
      {
         depth--;
         if(depth == 0 && start >= 0)
         {
            int len = ArraySize(items);
            ArrayResize(items, len + 1);
            items[len] = StringSubstr(raw, start, j - start);
            start = -1;
         }
      }
   }
   return ArraySize(items);
}

int ExtractStringArray(string json, string key, string &items[])
{
   ArrayResize(items, 0);
   string raw;
   if(!ExtractArrayRaw(json, key, raw))
      return 0;
   int n = StringLen(raw);
   bool inStr = false;
   string cur = "";
   for(int j = 0; j < n; j++)
   {
      ushort c = StringGetCharacter(raw, j);
      if(inStr)
      {
         if(c == '\\')
         {
            j++;
            if(j < n)
               cur += StringSubstr(raw, j, 1);
            continue;
         }
         if(c == '"')
         {
            int len = ArraySize(items);
            ArrayResize(items, len + 1);
            items[len] = cur;
            cur = "";
            inStr = false;
            continue;
         }
         cur += StringSubstr(raw, j, 1);
         continue;
      }
      if(c == '"')
      {
         cur = "";
         inStr = true;
      }
   }
   return ArraySize(items);
}

string JsonEscape(string s)
{
   string out = "";
   int n = StringLen(s);
   for(int i = 0; i < n; i++)
   {
      string c = StringSubstr(s, i, 1);
      if(c == "\"" || c == "\\")
         out += "\\" + c;
      else if(c == "\r" || c == "\n" || c == "\t")
         out += " ";
      else
         out += c;
   }
   return out;
}

void AddUniqueSymbol(string sym, string &list[])
{
   StringTrimLeft(sym);
   StringTrimRight(sym);
   if(sym == "")
      return;
   int n = ArraySize(list);
   for(int i = 0; i < n; i++)
      if(list[i] == sym)
         return;
   if(n >= 60)
      return;
   ArrayResize(list, n + 1);
   list[n] = sym;
}

bool IsTerminalConnected()
{
   return (TerminalInfoInteger(TERMINAL_CONNECTED) == 1 && AccountInfoInteger(ACCOUNT_LOGIN) > 0);
}

string TradeModeName()
{
   long mode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(mode == 0)
      return "demo";
   if(mode == 1)
      return "contest";
   if(mode == 2)
      return "real";
   return "unknown";
}

string AccountJson()
{
   string s = "{";
   s += "\"login\":\"" + IntegerToString((long)AccountInfoInteger(ACCOUNT_LOGIN)) + "\",";
   s += "\"server\":\"" + JsonEscape(AccountInfoString(ACCOUNT_SERVER)) + "\",";
   s += "\"company\":\"" + JsonEscape(AccountInfoString(ACCOUNT_COMPANY)) + "\",";
   s += "\"name\":\"" + JsonEscape(AccountInfoString(ACCOUNT_NAME)) + "\",";
   s += "\"currency\":\"" + JsonEscape(AccountInfoString(ACCOUNT_CURRENCY)) + "\",";
   s += "\"leverage\":" + IntegerToString((long)AccountInfoInteger(ACCOUNT_LEVERAGE)) + ",";
   s += "\"balance\":" + DoubleToString(AccountInfoDouble(ACCOUNT_BALANCE), 2) + ",";
   s += "\"equity\":" + DoubleToString(AccountInfoDouble(ACCOUNT_EQUITY), 2) + ",";
   s += "\"free_margin\":" + DoubleToString(AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2) + ",";
   s += "\"margin_level\":" + DoubleToString(AccountInfoDouble(ACCOUNT_MARGIN_LEVEL), 2) + ",";
   s += "\"trade_mode\":\"" + TradeModeName() + "\",";
   s += "\"trade_allowed\":" + (AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) ? "true" : "false");
   s += "}";
   return s;
}

//+------------------------------------------------------------------+
//| MetaTrader 5 platform specifics                                  |
//+------------------------------------------------------------------+
bool TickFor(string sym, double &bid, double &ask, long &t)
{
   if(!SymbolSelect(sym, true))
      return false;
   MqlTick tick;
   if(!SymbolInfoTick(sym, tick))
      return false;
   if(tick.bid <= 0 || tick.ask <= 0)
      return false;
   bid = tick.bid;
   ask = tick.ask;
   t = (long)tick.time;
   return true;
}

void CollectSymbols(string &list[])
{
   ArrayResize(list, 0);
   for(int i = 0; i < ArraySize(g_track); i++)
      AddUniqueSymbol(g_track[i], list);
   string extra = InpSymbols;
   string cur = "";
   int n = StringLen(extra);
   for(int i = 0; i <= n; i++)
   {
      string c = (i < n) ? StringSubstr(extra, i, 1) : ",";
      if(c == ",")
      {
         AddUniqueSymbol(cur, list);
         cur = "";
      }
      else
         cur += c;
   }
   int total = PositionsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0 || !PositionSelectByTicket(ticket))
         continue;
      AddUniqueSymbol(PositionGetString(POSITION_SYMBOL), list);
   }
}

string QuotesJson()
{
   string out = "";
   string syms[];
   CollectSymbols(syms);
   for(int i = 0; i < ArraySize(syms); i++)
   {
      double bid = 0, ask = 0;
      long t = 0;
      if(!TickFor(syms[i], bid, ask, t))
         continue;
      if(out != "")
         out += ",";
      out += "{\"symbol\":\"" + JsonEscape(syms[i]) + "\"";
      out += ",\"bid\":" + DoubleToString(bid, 10);
      out += ",\"ask\":" + DoubleToString(ask, 10);
      out += ",\"time\":" + IntegerToString(t);
      out += "}";
   }
   return "[" + out + "]";
}

string PositionsJson()
{
   string out = "";
   int total = PositionsTotal();
   for(int i = 0; i < total; i++)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0 || !PositionSelectByTicket(ticket))
         continue;
      string sym = PositionGetString(POSITION_SYMBOL);
      long ptype = PositionGetInteger(POSITION_TYPE);
      string side = (ptype == POSITION_TYPE_BUY) ? "buy" : "sell";
      double sl = PositionGetDouble(POSITION_SL);
      double tp = PositionGetDouble(POSITION_TP);
      if(out != "")
         out += ",";
      out += "{\"ticket\":\"" + IntegerToString((long)ticket) + "\"";
      out += ",\"symbol\":\"" + JsonEscape(sym) + "\"";
      out += ",\"side\":\"" + side + "\"";
      out += ",\"volume\":" + DoubleToString(PositionGetDouble(POSITION_VOLUME), 2);
      out += ",\"open_price\":" + DoubleToString(PositionGetDouble(POSITION_PRICE_OPEN), 10);
      out += ",\"sl\":" + ((sl > 0) ? DoubleToString(sl, 10) : "null");
      out += ",\"tp\":" + ((tp > 0) ? DoubleToString(tp, 10) : "null");
      out += ",\"profit\":" + DoubleToString(PositionGetDouble(POSITION_PROFIT), 2);
      out += ",\"swap\":" + DoubleToString(PositionGetDouble(POSITION_SWAP), 2);
      out += ",\"comment\":\"" + JsonEscape(PositionGetString(POSITION_COMMENT)) + "\"";
      out += ",\"magic\":" + IntegerToString((long)PositionGetInteger(POSITION_MAGIC));
      out += ",\"time\":" + IntegerToString((long)PositionGetInteger(POSITION_TIME));
      out += "}";
   }
   return "[" + out + "]";
}

string BuildPayload()
{
   bool conn = IsTerminalConnected();
   string s = "{";
   s += "\"platform\":\"MT5\",";
   s += "\"ea_version\":\"" + EA_VERSION + "\",";
   s += "\"key\":\"" + JsonEscape(InpBridgeKey) + "\",";
   s += "\"connected\":" + (conn ? "true" : "false") + ",";
   s += "\"account\":" + (conn ? AccountJson() : "null") + ",";
   s += "\"quotes\":" + (conn ? QuotesJson() : "[]") + ",";
   s += "\"positions\":" + (conn ? PositionsJson() : "[]") + ",";
   s += "\"results\":[" + g_resultsJson + "]";
   s += "}";
   return s;
}

ENUM_ORDER_TYPE_FILLING FillingMode(string sym)
{
   long modes = SymbolInfoInteger(sym, SYMBOL_FILLING_MODE);
   if((modes & SYMBOL_FILLING_FOK) != 0)
      return ORDER_FILLING_FOK;
   if((modes & SYMBOL_FILLING_IOC) != 0)
      return ORDER_FILLING_IOC;
   return ORDER_FILLING_RETURN;
}

void DoOpen(string cmdId, string sym, string side, double vol, double sl, double tp, string comment, long magic)
{
   string why = "";
   if(!CanTrade(why))
   {
      AddResult(cmdId, false, "", 0, why);
      return;
   }
   if(!SymbolSelect(sym, true))
   {
      AddResult(cmdId, false, "", 0, "Symbol not found at this broker: " + sym);
      return;
   }
   MqlTick tick;
   if(!SymbolInfoTick(sym, tick) || tick.ask <= 0 || tick.bid <= 0)
   {
      AddResult(cmdId, false, "", 0, "No current price for " + sym + " (market closed?)");
      return;
   }
   double vmin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   double vstep = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   if(vstep > 0)
      vol = MathRound(vol / vstep) * vstep;
   vol = NormalizeDouble(vol, 2);
   if(vol <= 0 || vol < vmin)
   {
      AddResult(cmdId, false, "", 0, "Volume " + DoubleToString(vol, 2) + " is below the broker minimum " + DoubleToString(vmin, 2));
      return;
   }
   if(vmax > 0 && vol > vmax)
      vol = vmax;
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   MqlTradeRequest req;
   MqlTradeResult res;
   ZeroMemory(req);
   ZeroMemory(res);
   req.action = TRADE_ACTION_DEAL;
   req.symbol = sym;
   req.volume = vol;
   req.type = (side == "sell") ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;
   req.price = (side == "sell") ? tick.bid : tick.ask;
   req.sl = (sl > 0) ? NormalizeDouble(sl, digits) : 0;
   req.tp = (tp > 0) ? NormalizeDouble(tp, digits) : 0;
   req.deviation = (ulong)InpSlippage;
   req.magic = (ulong)magic;
   req.comment = comment;
   req.type_time = ORDER_TIME_GTC;
   req.type_filling = FillingMode(sym);
   ResetLastError();
   if(!OrderSend(req, res))
   {
      AddResult(cmdId, false, "", 0, "OrderSend failed: error " + IntegerToString(GetLastError()) + " " + res.comment);
      return;
   }
   if(res.retcode != TRADE_RETCODE_DONE && res.retcode != TRADE_RETCODE_PLACED && res.retcode != TRADE_RETCODE_DONE_PARTIAL)
   {
      AddResult(cmdId, false, "", 0, "Broker rejected the order (" + IntegerToString((long)res.retcode) + "): " + res.comment);
      return;
   }
   long posId = (long)res.position;
   if(posId == 0)
      posId = (long)res.order;
   double fill = (res.price > 0) ? res.price : req.price;
   AddResult(cmdId, true, IntegerToString(posId), fill, "opened");
}

void DoClose(string cmdId, string posId)
{
   string why = "";
   if(!CanTrade(why))
   {
      AddResult(cmdId, false, posId, 0, why);
      return;
   }
   long ticket = StringToInteger(posId);
   if(ticket <= 0)
   {
      AddResult(cmdId, false, posId, 0, "Invalid position id: " + posId);
      return;
   }
   if(!PositionSelectByTicket((ulong)ticket))
   {
      AddResult(cmdId, false, posId, 0, "Position " + posId + " was not found at the broker (already closed?)");
      return;
   }
   string sym = PositionGetString(POSITION_SYMBOL);
   double vol = PositionGetDouble(POSITION_VOLUME);
   long ptype = PositionGetInteger(POSITION_TYPE);
   long magic = PositionGetInteger(POSITION_MAGIC);
   MqlTick tick;
   if(!SymbolInfoTick(sym, tick) || tick.ask <= 0 || tick.bid <= 0)
   {
      AddResult(cmdId, false, posId, 0, "No current price for " + sym + " (market closed?)");
      return;
   }
   MqlTradeRequest req;
   MqlTradeResult res;
   ZeroMemory(req);
   ZeroMemory(res);
   req.action = TRADE_ACTION_DEAL;
   req.position = (ulong)ticket;
   req.symbol = sym;
   req.volume = vol;
   req.type = (ptype == POSITION_TYPE_BUY) ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;
   req.price = (ptype == POSITION_TYPE_BUY) ? tick.bid : tick.ask;
   req.deviation = (ulong)InpSlippage;
   req.magic = (ulong)magic;
   req.comment = "iBOT close";
   req.type_time = ORDER_TIME_GTC;
   req.type_filling = FillingMode(sym);
   ResetLastError();
   if(!OrderSend(req, res))
   {
      AddResult(cmdId, false, posId, 0, "OrderSend failed: error " + IntegerToString(GetLastError()) + " " + res.comment);
      return;
   }
   if(res.retcode != TRADE_RETCODE_DONE && res.retcode != TRADE_RETCODE_DONE_PARTIAL)
   {
      AddResult(cmdId, false, posId, 0, "Broker rejected the close (" + IntegerToString((long)res.retcode) + "): " + res.comment);
      return;
   }
   double fill = (res.price > 0) ? res.price : req.price;
   AddResult(cmdId, true, posId, fill, "closed");
}

int OnInit()
{
   int ms = InpPollMs;
   if(ms < 500)
      ms = 500;
   if(ms > 10000)
      ms = 10000;
   g_keyWarned = false;
   g_webWarned = false;
   Print("iBOT bridge EA ", EA_VERSION, " (MT5) starting. Server: ", InpServerUrl, ", poll every ", ms, " ms, magic ", InpMagic);
   EventSetMillisecondTimer(ms);
   Poll();
   return(INIT_SUCCEEDED);
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   Print("iBOT bridge EA stopped (reason ", reason, ").");
}

void OnTimer()
{
   Poll();
}

bool CanTrade(string &why)
{
   if(!InpEnableTrading)
   {
      why = "Trading is disabled: InpEnableTrading=false in the EA inputs";
      return false;
   }
   if(TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) == 0)
   {
      why = "AutoTrading is OFF in the MetaTrader terminal (toolbar button)";
      return false;
   }
   if(MQLInfoInteger(MQL_TRADE_ALLOWED) == 0)
   {
      why = "Algo trading is disabled for this EA (EA properties -> Common -> Allow Algo Trading)";
      return false;
   }
   if(AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) == 0)
   {
      why = "Trading is disabled for this account (investor password or broker restriction)";
      return false;
   }
   if(AccountInfoInteger(ACCOUNT_TRADE_EXPERT) == 0)
   {
      why = "Expert trading is disabled for this account by the broker";
      return false;
   }
   return true;
}

void AddResult(string id, bool ok, string posId, double price, string message)
{
   if(g_resultsJson != "")
      g_resultsJson += ",";
   g_resultsJson += "{\"id\":\"" + JsonEscape(id) + "\"";
   g_resultsJson += ",\"ok\":" + (ok ? "true" : "false");
   if(posId != "")
      g_resultsJson += ",\"position_id\":\"" + JsonEscape(posId) + "\"";
   if(price > 0)
      g_resultsJson += ",\"price\":" + DoubleToString(price, 10);
   g_resultsJson += ",\"message\":\"" + JsonEscape(message) + "\"}";
   Print("iBOT bridge: result: ", (ok ? "OK" : "FAILED"), " (", posId, ") ", message);
}

void ProcessResponse(string resp)
{
   string trackItems[];
   if(ExtractStringArray(resp, "track", trackItems) > 0)
   {
      ArrayResize(g_track, ArraySize(trackItems));
      for(int i = 0; i < ArraySize(trackItems); i++)
         g_track[i] = trackItems[i];
   }
   string cmds[];
   int n = ExtractObjectArray(resp, "commands", cmds);
   for(int i = 0; i < n; i++)
   {
      string obj = cmds[i];
      string id = ExtractString(obj, "id");
      string cmd = ExtractString(obj, "cmd");
      if(id == "")
         continue;
      if(cmd == "open")
      {
         string sym = ExtractString(obj, "symbol");
         string side = ExtractString(obj, "side");
         double vol = ExtractNumber(obj, "volume", 0);
         double sl = ExtractNumber(obj, "sl", 0);
         double tp = ExtractNumber(obj, "tp", 0);
         string cmt = ExtractString(obj, "comment");
         long magic = (long)ExtractNumber(obj, "magic", InpMagic);
         DoOpen(id, sym, side, vol, sl, tp, cmt, magic);
      }
      else if(cmd == "close")
      {
         DoClose(id, ExtractString(obj, "position_id"));
      }
      else
      {
         AddResult(id, false, "", 0, "Unsupported command: " + cmd);
      }
   }
   if(InpVerboseLog)
      Print("iBOT bridge: ", n, " command(s) processed, ", ArraySize(g_track), " tracked symbol(s)");
}

void Poll()
{
   g_lastPoll = (uint)GetTickCount();
   if(StringLen(InpBridgeKey) < 8)
   {
      if(!g_keyWarned)
      {
         g_keyWarned = true;
         Print("iBOT bridge: InpBridgeKey is empty. Create a bridge key in the iBOT Broker tab and paste it into the EA inputs.");
      }
      return;
   }
   string url = InpServerUrl;
   StringTrimLeft(url);
   StringTrimRight(url);
   while(StringLen(url) > 0 && StringSubstr(url, StringLen(url) - 1, 1) == "/")
      url = StringSubstr(url, 0, StringLen(url) - 1);
   if(url == "")
   {
      Print("iBOT bridge: InpServerUrl is empty.");
      return;
   }
   url = url + "/api/ea/poll";
   string body = BuildPayload();
   char post[];
   StringToCharArray(body, post, 0, WHOLE_ARRAY, CP_UTF8);
   int postLen = ArraySize(post);
   if(postLen > 0 && post[postLen - 1] == 0)
      postLen--;
   char result[];
   string resHeaders = "";
   ResetLastError();
   int code = WebRequest("POST", url, "", "", 5000, post, postLen, result, resHeaders);
   if(code == -1)
   {
      int err = GetLastError();
      if(!g_webWarned || err != 4014)
      {
         g_webWarned = true;
         string hint = "";
         if(err == 4014)
            hint = " Add the iBOT Server URL under Tools > Options > Expert Advisors > Allow WebRequest for listed URL.";
         Print("iBOT bridge: WebRequest failed (error ", err, ").", hint);
      }
      return;
   }
   string resp = CharArrayToString(result, 0, WHOLE_ARRAY, CP_UTF8);
   if(code == 401)
   {
      Print("iBOT bridge: authentication failed (HTTP 401). Check InpBridgeKey (the key may have been rotated in the iBOT Broker tab).");
      return;
   }
   if(code != 200)
   {
      Print("iBOT bridge: server returned HTTP ", code, ": ", StringSubstr(resp, 0, 200));
      return;
   }
   g_webWarned = false;
   if(InpVerboseLog)
      Print("iBOT bridge poll: ", resp);
   ProcessResponse(resp);
}
