from flask import Flask, render_template, request
from flask_socketio import SocketIO, emit
import random
import threading
import time
import socket

app = Flask(__name__)
app.config['SECRET_KEY'] = 'secret!'
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')

# --- 规则配置 ---
SUITS = ['♦', '♣', '♥', '♠'] 
RANKS = ['3', '4', '5', '6', '7', '8', '9', '10', 'J', 'Q', 'K', 'A', '2', 'SJ', 'BJ']
VALUES = {r: i for i, r in enumerate(RANKS)} 
SCORES = {'5': 5, '10': 10, 'K': 10}

# 牌型常量
TYPE_NORMAL = 1
TYPE_510K_MIXED = 50
TYPE_510K_PURE = 60
TYPE_BOMB_4 = 70
TYPE_BOMB_KING = 100

class Card:
    def __init__(self, suit, rank, uid):
        self.suit = suit
        self.rank = rank
        self.uid = uid
        self.value = VALUES[rank]
        self.score = SCORES.get(rank, 0)
        
        # 区分大小王颜色
        if rank == 'BJ': # 大王
            self.color_type = 'red'
        elif rank == 'SJ': # 小王
            self.color_type = 'black'
        else:
            self.color_type = 'red' if suit in ['♥', '♦'] else 'black'
            
    def to_dict(self): return self.__dict__

class GameState:
    def __init__(self):
        self.connected_players = [] 
        self.is_playing = False
        self.players = {} 
        self.turn_order = []
        self.current_turn_index = 0
        
        self.last_play = None 
        self.played_cards_on_table = {} 
        
        self.pass_count = 0
        self.round_scores = {0:0, 1:0, 2:0, 3:0} 
        self.total_scores = {0:0, 1:0, 2:0, 3:0} 
        self.table_points = 0 
        self.winners = [] 
        self.game_over = False

    def add_player(self, sid, ip):
        if self.is_playing: return False
        if any(p[0] == sid for p in self.connected_players): return True
        if len(self.connected_players) >= 4: return False
        self.connected_players.append((sid, ip))
        return True

    def remove_player(self, sid):
        if not self.is_playing:
            self.connected_players = [p for p in self.connected_players if p[0] != sid]

    def init_game_structure(self):
        self.players = {}
        self.turn_order = []
        self.total_scores = {0:0, 1:0, 2:0, 3:0}
        
        for i, (sid, ip) in enumerate(self.connected_players):
            self.turn_order.append(sid)
            self.players[sid] = {'hand': [], 'is_bot': False, 'finished': False, 'name': f"玩家{i+1}"}

        bot_count = 4 - len(self.connected_players)
        for i in range(bot_count):
            bot_id = f"BOT_{i+1}"
            self.turn_order.append(bot_id)
            self.players[bot_id] = {'hand': [], 'is_bot': True, 'finished': False, 'name': f"机器人{i+1}"}
            
        self.start_round()

    def start_round(self):
        self.is_playing = True
        self.last_play = None
        self.played_cards_on_table = {} 
        self.pass_count = 0
        self.round_scores = {0:0, 1:0, 2:0, 3:0}
        self.table_points = 0
        self.winners = []
        self.game_over = False
        self.current_turn_index = random.randint(0, 3)

        for sid in self.players:
            self.players[sid]['finished'] = False
            self.players[sid]['hand'] = []

        deck = []
        uid = 0
        for _ in range(2): 
            for s in SUITS:
                for r in RANKS[:-2]: deck.append(Card(s, r, uid)); uid += 1
            deck.append(Card('Joker', 'SJ', uid)); uid += 1
            deck.append(Card('Joker', 'BJ', uid)); uid += 1
        random.shuffle(deck)
        
        for i in range(4):
            sid = self.turn_order[i]
            hand = deck[i*27 : (i+1)*27]
            def sort_key(c):
                is_special = 0 if c.rank in ['5', '10', 'K'] else 1
                return (is_special, c.value, c.suit)
            hand.sort(key=sort_key)
            self.players[sid]['hand'] = hand

game = GameState()

# --- 核心逻辑 ---
def get_hand_type(cards):
    if not cards: return None
    n = len(cards)
    cards.sort(key=lambda c: c.value)
    vals = [c.value for c in cards]
    ranks = [c.rank for c in cards]
    suits = [c.suit for c in cards]

    if n == 4 and ranks.count('SJ') == 2 and ranks.count('BJ') == 2: return (TYPE_BOMB_KING, 999, 0, 4)
    if n == 4 and len(set(vals)) == 1:
        if all(s in ['♥', '♦'] for s in suits) or all(s in ['♠', '♣'] for s in suits): return (TYPE_BOMB_4, vals[0], 0, 4)
        else: return (TYPE_NORMAL, vals[0], 0, 4)
    if n == 3 and set(ranks) == {'5', '10', 'K'}:
        if len(set(suits)) == 1: return (TYPE_510K_PURE, {'♠':4, '♥':3, '♣':2, '♦':1}.get(suits[0], 0), 0, 3)
        else: return (TYPE_510K_MIXED, 0, 0, 3)
    if len(set(vals)) == 1: return (TYPE_NORMAL, vals[0], 0, n)
    return None

def can_beat(new_p, last_p):
    nt, nv1, nv2, nc = new_p
    lt, lv1, lv2, lc = last_p
    if nt >= TYPE_510K_MIXED and lt == TYPE_NORMAL: return True
    if nt >= TYPE_510K_MIXED and lt >= TYPE_510K_MIXED:
        if nt > lt: return True
        if nt < lt: return False
        if nt == TYPE_510K_PURE: return nv1 > lv1
        if nt == TYPE_BOMB_4: return nv1 > lv1
        return False
    if nt == TYPE_NORMAL and lt == TYPE_NORMAL:
        if nc != lc: return False
        return nv1 > lv1
    return False

def get_all_playable_hands(hand, last_play=None):
    valid_moves = []
    def add_if_valid(cards):
        t = get_hand_type(cards)
        if not t: return
        if last_play:
            if can_beat(t, last_play['type_data']): valid_moves.append((cards, t))
        else: valid_moves.append((cards, t))

    groups = {}
    for c in hand: groups.setdefault(c.value, []).append(c)
    target_count = last_play['type_data'][3] if last_play and last_play['type_data'][0] == TYPE_NORMAL else None

    for v, cs in groups.items():
        for count in range(1, 5):
            if len(cs) >= count:
                if target_count and count != target_count: continue
                add_if_valid(cs[:count])

    fives, tens, kings = [c for c in hand if c.rank=='5'], [c for c in hand if c.rank=='10'], [c for c in hand if c.rank=='K']
    if fives and tens and kings:
        for f in fives[:2]:
            for t in tens[:2]:
                for k in kings[:2]: add_if_valid([f, t, k])

    for v, cs in groups.items():
        if len(cs) >= 4:
            reds = [c for c in cs if c.color_type == 'red']
            if len(reds) >= 4: add_if_valid(reds[:4])
            blacks = [c for c in cs if c.color_type == 'black']
            if len(blacks) >= 4: add_if_valid(blacks[:4])

    sjs, bjs = [c for c in hand if c.rank=='SJ'], [c for c in hand if c.rank=='BJ']
    if len(sjs) >= 2 and len(bjs) >= 2: add_if_valid(sjs[:2] + bjs[:2])
    return valid_moves

def next_turn_logic():
    if game.game_over: return
    active = [sid for sid in game.turn_order if not game.players[sid]['finished']]
    
    if len(active) <= 1:
        game.game_over = True
        if active:
            # 没打完的算最后一名
            pass 
        
        result_data = []
        # 1. 赢家
        for rank_idx, winner_sid in enumerate(game.winners):
            p_idx = game.turn_order.index(winner_sid)
            game.total_scores[p_idx] += game.round_scores[p_idx]
            result_data.append({
                'name': game.players[winner_sid]['name'],
                'rank_str': f"第 {rank_idx + 1} 名",
                'round_score': game.round_scores[p_idx],
                'total_score': game.total_scores[p_idx],
                'is_winner': True
            })
            
        # 2. 输家
        if active:
            loser_sid = active[0]
            p_idx = game.turn_order.index(loser_sid)
            game.total_scores[p_idx] += game.round_scores[p_idx]
            result_data.append({
                'name': game.players[loser_sid]['name'],
                'rank_str': f"第 {len(game.winners) + 1} 名",
                'round_score': game.round_scores[p_idx],
                'total_score': game.total_scores[p_idx],
                'is_winner': False
            })

        socketio.emit('round_over', {'results': result_data})
        return

    curr_sid = game.turn_order[game.current_turn_index]
    if game.players[curr_sid]['finished']:
        game.current_turn_index = (game.current_turn_index + 1) % 4
        threading.Thread(target=next_turn_logic).start()
        return

    update_all()

    if game.players[curr_sid].get('is_bot'):
        threading.Thread(target=run_bot_thread, args=(curr_sid, app)).start()

def run_bot_thread(sid, flask_app):
    with flask_app.app_context():
        try:
            time.sleep(1.5)
            bot_play(sid)
        except: pass_action(sid)

def bot_play(sid):
    hand = game.players[sid]['hand']
    if not hand: pass_action(sid); return
    try: valid_moves = get_all_playable_hands(hand, game.last_play)
    except: valid_moves = []

    if valid_moves:
        valid_moves.sort(key=lambda x: (x[1][0], x[1][1], -len(x[0])))
        best_cards, best_type = valid_moves[0]
        play_action(sid, best_cards, best_type)
    else:
        if game.last_play is None:
            c = hand[0]
            play_action(sid, [c], (TYPE_NORMAL, c.value, 0, 1))
        else:
            pass_action(sid)

def play_action(sid, cards, t_data):
    idx = game.turn_order.index(sid)
    hand = game.players[sid]['hand']
    card_uids = [c.uid for c in cards]
    game.players[sid]['hand'] = [c for c in hand if c.uid not in card_uids]
    game.table_points += sum(c.score for c in cards)
    
    if game.last_play is None:
        game.played_cards_on_table = {}
    
    game.played_cards_on_table[idx] = [c.to_dict() for c in cards]
    
    game.last_play = {'player_id': idx, 'cards': [c.to_dict() for c in cards], 'type_data': t_data}
    game.pass_count = 0
    if not game.players[sid]['hand']:
        game.players[sid]['finished'] = True
        game.winners.append(sid)
    game.current_turn_index = (game.current_turn_index + 1) % 4
    threading.Thread(target=next_turn_logic).start()

def pass_action(sid):
    game.pass_count += 1
    if game.pass_count >= 3:
        winner_idx = game.last_play['player_id']
        game.round_scores[winner_idx] += game.table_points
        game.table_points = 0
        game.last_play = None 
        game.current_turn_index = winner_idx
        game.pass_count = 0
    else:
        game.current_turn_index = (game.current_turn_index + 1) % 4
    threading.Thread(target=next_turn_logic).start()

def update_all():
    for i, sid in enumerate(game.turn_order):
        if sid.startswith('BOT_'): continue
        others = []
        for j in range(4):
            p_sid = game.turn_order[j]
            p_hand = game.players[p_sid]['hand']
            others.append({
                'index': j,
                'name': game.players[p_sid]['name'],
                'count': len(p_hand),
                'is_bot': game.players[p_sid].get('is_bot', False),
                'score': game.round_scores[j], 
                'finished': game.players[p_sid]['finished']
            })
        d = {
            'hand': [c.to_dict() for c in game.players[sid]['hand']],
            'turn': game.current_turn_index,
            'my_index': i,
            'my_score': game.round_scores[i], 
            'last_play': game.last_play, 
            'played_cards': game.played_cards_on_table, 
            'table_points': game.table_points,
            'others': others,
            'must_play': game.last_play is None
        }
        socketio.emit('game_state', d, room=sid)

def broadcast_room_info():
    info = {
        'count': len(game.connected_players),
        'players': [f"玩家 {i+1}" for i in range(len(game.connected_players))],
        'is_playing': game.is_playing
    }
    socketio.emit('room_info', info)

@socketio.on('connect')
def on_connect():
    if game.add_player(request.sid, request.remote_addr):
        print(f"✅ 玩家加入: {request.sid}")
        broadcast_room_info()
    else:
        emit('message', {'msg': '房间已满或游戏进行中'})

@socketio.on('disconnect')
def on_disconnect():
    game.remove_player(request.sid)
    broadcast_room_info()

@socketio.on('start_game')
def start_game():
    if not game.connected_players: return
    if request.sid != game.connected_players[0][0]: return
    game.init_game_structure()
    next_turn_logic()

@socketio.on('next_round')
def next_round():
    if not game.connected_players: return
    if request.sid != game.connected_players[0][0]: return
    game.start_round()
    next_turn_logic()

@socketio.on('play_cards')
def handle_play(data):
    sid = request.sid
    if sid not in game.turn_order: return
    idx = game.turn_order.index(sid)
    if idx != game.current_turn_index: return

    hand = game.players[sid]['hand']
    target_uids = [int(uid) for uid in data['cards']]
    sel = [c for c in hand if c.uid in target_uids]
    
    if not sel: return
    t_data = get_hand_type(sel)
    if not t_data: emit('message', {'msg': '❌ 牌型不合法'}); return
    if game.last_play and not can_beat(t_data, game.last_play['type_data']):
        emit('message', {'msg': '❌ 打不过'}); return
            
    play_action(sid, sel, t_data)

@socketio.on('pass_turn')
def handle_pass():
    sid = request.sid
    if sid not in game.turn_order: return
    idx = game.turn_order.index(sid)
    if idx != game.current_turn_index: return
    
    # 1. 必须出牌的情况（新一轮）
    if not game.last_play: 
        emit('message', {'msg': '❌ 必须出牌'}); return
    
    # 2. 检查是否有牌可压（如果有，禁止过牌）
    hand = game.players[sid]['hand']
    possible_moves = get_all_playable_hands(hand, game.last_play)
    
    if possible_moves:
        emit('message', {'msg': '❌ 你有牌必出！'}); return

    pass_action(sid)

@app.route('/')
def index(): return render_template('index.html')

if __name__ == '__main__':
    import os
    # 这一行很关键：获取云服务器分配的端口，如果没有（比如在本地）就用 5000
    port = int(os.environ.get("PORT", 5000))
    
    print(f"Server starting on port: {port}")
    # debug 改为 False，生产环境更稳定
    socketio.run(app, host='0.0.0.0', port=port, debug=False)

