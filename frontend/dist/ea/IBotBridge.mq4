//+------------------------------------------------------------------+
//| IBotBridge.mq4                                                   |
//| iBOT FOREX AI - free MetaTrader 4 bridge Expert Advisor          |
//|                                                                  |
//| HOW IT WORKS                                                     |
//|   The EA polls the iBOT backend (POST /api/ea/poll) and reports  |
//|   account state, quotes for the requested symbols, open          |
//|   positions and command results. The backend answers with        |
//|   commands (open / close) produced by the iBOT trading engine    |
//|   after its own risk checks and live-trading arming gates.       |
//|   All decisions stay on the iBOT server; the EA only executes.   |
//|                                                                  |
//| SETUP (MetaTrader 4)                                             |
//|   1. In iBOT: Broker tab -> EA bridge -> create/copy the bridge  |
//|      key and note the Server URL shown there.                    |
//|   2. Copy this file to MQL4\Experts\ and compile it in MetaEditor|
//|   3. Tools -> Options -> Expert Advisors -> tick "Allow WebRequest|
//|      for listed URL" and add the iBOT Server URL exactly         |
//|      (e.g. http://192.168.1.10:8000).                            |
//|   4. Attach the EA to any chart, enable "Allow live trading",    |
//|      and paste InpBridgeKey and InpServerUrl into the inputs.    |
//|      (DLL imports are NOT required.)                             |
//|   5. Turn AutoTrading ON in the terminal toolbar.                |
//+------------------------------------------------------------------+
#property copyright "iBOT FOREX AI"
#property link      ""
#property version   "1.00"
#property description "iBOT FOREX AI - MetaTrader 4 polling bridge"
#property strict

input string InpServerUrl     = "http://127.0.0.1:8000"; // iBOT server URL (no trailing slash)
input string InpBridgeKey     = "";                       // Bridge key (iBOT: Broker tab -> EA bridge)
input int    InpPollMs        = 1000;                     // Poll interval in milliseconds (>= 500)
input int    InpMagic         = 260101;                   // Magic number for orders placed by the EA
input int    InpSlippage      = 20;                       // Max slippage (points)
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
//| MetaTrader 4 platform specifics                                  |
//+------------------------------------------------------------------+
bool TickFor(string sym, double &bid, double &ask, long &t)
{
   SymbolSelect(sym, true);
   bid = MarketInfo(sym, MODE_BID);
   ask = MarketInfo(sym, MODE_ASK);
   if(bid <= 0 || ask <= 0)
      return false;
   t = (long)TimeCurrent();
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
   int total = OrdersTotal();
   for(int i = 0; i < total; i++)
   {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_TRADES))
         continue;
      AddUniqueSymbol(OrderSymbol(), list);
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
   int total = OrdersTotal();
   for(int i = 0; i < total; i++)
   {
      if(!OrderSelect(i, SELECT_BY_POS, MODE_TRADES))
         continue;
      if(OrderType() > OP_SELL)
         continue; // pending orders are not positions
      string sym = OrderSymbol();
      string side = (OrderType() == OP_BUY) ? "buy" : "sell";
      double sl = OrderStopLoss();
      double tp = OrderTakeProfit();
      if(out != "")
         out += ",";
      out += "{\"ticket\":\"" + IntegerToString(OrderTicket()) + "\"";
      out += ",\"symbol\":\"" + JsonEscape(sym) + "\"";
      out += ",\"side\":\"" + side + "\"";
      out += ",\"volume\":" + DoubleToString(OrderLots(), 2);
      out += ",\"open_price\":" + DoubleToString(OrderOpenPrice(), 10);
      out += ",\"sl\":" + ((sl > 0) ? DoubleToString(sl, 10) : "null");
      out += ",\"tp\":" + ((tp > 0) ? DoubleToString(tp, 10) : "null");
      out += ",\"profit\":" + DoubleToString(OrderProfit(), 2);
      out += ",\"swap\":" + DoubleToString(OrderSwap(), 2);
      out += ",\"commission\":" + DoubleToString(OrderCommission(), 2);
      out += ",\"comment\":\"" + JsonEscape(OrderComment()) + "\"";
      out += ",\"magic\":" + IntegerToString(OrderMagicNumber());
      out += ",\"time\":" + IntegerToString(OrderOpenTime());
      out += "}";
   }
   return "[" + out + "]";
}

string BuildPayload()
{
   bool conn = IsTerminalConnected();
   string s = "{";
   s += "\"platform\":\"MT4\",";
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

void DoOpen(string cmdId, string sym, string side, double vol, double sl, double tp, string comment, long magic)
{
   string why = "";
   if(!CanTrade(why))
   {
      AddResult(cmdId, false, "", 0, why);
      return;
   }
   SymbolSelect(sym, true);
   RefreshRates();
   double bid = MarketInfo(sym, MODE_BID);
   double ask = MarketInfo(sym, MODE_ASK);
   if(bid <= 0 || ask <= 0)
   {
      AddResult(cmdId, false, "", 0, "No current price for " + sym + " (market closed or symbol not in Market Watch)");
      return;
   }
   double vmin = MarketInfo(sym, MODE_MINLOT);
   double vmax = MarketInfo(sym, MODE_MAXLOT);
   double vstep = MarketInfo(sym, MODE_LOTSTEP);
   if(vstep > 0)
      vol = MathFloor(vol / vstep + 0.5) * vstep;
   vol = NormalizeDouble(vol, 2);
   if(vol <= 0 || vol < vmin)
   {
      AddResult(cmdId, false, "", 0, "Volume " + DoubleToString(vol, 2) + " is below the broker minimum " + DoubleToString(vmin, 2));
      return;
   }
   if(vmax > 0 && vol > vmax)
      vol = vmax;
   int digits = (int)MarketInfo(sym, MODE_DIGITS);
   double price = (side == "sell") ? bid : ask;
   double sln = (sl > 0) ? NormalizeDouble(sl, digits) : 0;
   double tpn = (tp > 0) ? NormalizeDouble(tp, digits) : 0;
   int type = (side == "sell") ? OP_SELL : OP_BUY;
   color clr = (type == OP_SELL) ? clrRed : clrBlue;
   ResetLastError();
   int ticket = OrderSend(sym, type, vol, price, InpSlippage, sln, tpn, comment, (int)magic, 0, clr);
   if(ticket < 0)
   {
      AddResult(cmdId, false, "", 0, "OrderSend failed: error " + IntegerToString(GetLastError()));
      return;
   }
   double fill = price;
   if(OrderSelect(ticket, SELECT_BY_TICKET))
   {
      if(OrderOpenPrice() > 0)
         fill = OrderOpenPrice();
   }
   AddResult(cmdId, true, IntegerToString(ticket), fill, "opened");
}

void DoClose(string cmdId, string posId)
{
   string why = "";
   if(!CanTrade(why))
   {
      AddResult(cmdId, false, posId, 0, why);
      return;
   }
   int ticket = (int)StringToInteger(posId);
   if(ticket <= 0)
   {
      AddResult(cmdId, false, posId, 0, "Invalid position id: " + posId);
      return;
   }
   if(!OrderSelect(ticket, SELECT_BY_TICKET))
   {
      AddResult(cmdId, false, posId, 0, "Position " + posId + " was not found at the broker (already closed?)");
      return;
   }
   if(OrderCloseTime() != 0)
   {
      AddResult(cmdId, false, posId, 0, "Position " + posId + " is already closed");
      return;
   }
   if(OrderType() > OP_SELL)
   {
      AddResult(cmdId, false, posId, 0, "Order " + posId + " is a pending order, not an open position");
      return;
   }
   string sym = OrderSymbol();
   double vol = OrderLots();
   int type = OrderType();
   RefreshRates();
   double bid = MarketInfo(sym, MODE_BID);
   double ask = MarketInfo(sym, MODE_ASK);
   if(bid <= 0 || ask <= 0)
   {
      AddResult(cmdId, false, posId, 0, "No current price for " + sym + " (market closed?)");
      return;
   }
   double price = (type == OP_BUY) ? bid : ask;
   ResetLastError();
   bool ok = OrderClose(ticket, vol, price, InpSlippage, clrWhite);
   if(!ok)
   {
      AddResult(cmdId, false, posId, 0, "OrderClose failed: error " + IntegerToString(GetLastError()));
      return;
   }
   AddResult(cmdId, true, posId, price, "closed");
}

int OnInit()
{
   int secs = InpPollMs / 1000;
   if(secs < 1)
      secs = 1;
   g_keyWarned = false;
   g_webWarned = false;
   Print("iBOT bridge EA ", EA_VERSION, " (MT4) starting. Server: ", InpServerUrl, ", poll every ", secs, "s, magic ", InpMagic);
   EventSetTimer(secs);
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

void OnTick()
{
   uint interval = (InpPollMs < 500) ? 500 : (uint)InpPollMs;
   if((uint)((uint)GetTickCount() - g_lastPoll) >= interval)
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
