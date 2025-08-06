import discord
from discord.ext import commands
import asyncio
import json
import os
import time
from keep_alive import keep_alive

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

DATA_FILE = "laundry_pools.json"

keep_alive()

def load_data():
    if not os.path.isfile(DATA_FILE):
        return {}
    with open(DATA_FILE, "r") as f:
        data = json.load(f)

    for pool_code, pool in data.items():
        pool["servers"] = set(pool.get("servers", []))
        # washers and dryers now store dict with user_id and start_time
        pool["washers"] = {int(k): v for k, v in pool.get("washers", {}).items()}
        pool["dryers"] = {int(k): v for k, v in pool.get("dryers", {}).items()}
        pool.setdefault("total_washers", 5)
        pool.setdefault("total_dryers", 5)
    return data

def save_data(data):
    serializable_data = {}
    for pool_code, pool in data.items():
        serializable_data[pool_code] = {
            "servers": list(pool["servers"]),
            # washers and dryers have values like {"user_id": int, "start_time": float}
            "washers": {str(k): v for k, v in pool["washers"].items()},
            "dryers": {str(k): v for k, v in pool["dryers"].items()},
            "total_washers": pool.get("total_washers", 5),
            "total_dryers": pool.get("total_dryers", 5),
        }
    with open(DATA_FILE, "w") as f:
        json.dump(serializable_data, f, indent=4)

pools = load_data()

server_pool_map = {}
for pool_code, pool in pools.items():
    for guild_id in pool["servers"]:
        server_pool_map[int(guild_id)] = pool_code

reminder_tasks = {}  # {(pool_code, machine_type, machine_number): asyncio.Task}

@bot.event
async def on_ready():
    await bot.tree.sync()
    print(f"✅ Logged in as {bot.user}")

    # Restart reminder tasks for all active reservations
    for pool_code, pool in pools.items():
        for washer_num, info in pool["washers"].items():
            user_id = info["user_id"]
            start_time = info["start_time"]
            user = bot.get_user(user_id)
            if user:
                channel = await find_channel_for_pool(pool["servers"])
                if channel:
                    schedule_reminder(pool_code, "washer", washer_num, user, channel, start_time)
        for dryer_num, info in pool["dryers"].items():
            user_id = info["user_id"]
            start_time = info["start_time"]
            user = bot.get_user(user_id)
            if user:
                channel = await find_channel_for_pool(pool["servers"])
                if channel:
                    schedule_reminder(pool_code, "dryer", dryer_num, user, channel, start_time)

async def find_channel_for_pool(server_ids):
    # Find the first available text channel the bot can send messages in any linked server
    for guild_id in server_ids:
        guild = bot.get_guild(int(guild_id))
        if guild:
            for channel in guild.text_channels:
                if channel.permissions_for(guild.me).send_messages:
                    return channel
    return None

def get_pool_for_guild(guild_id):
    pool_code = server_pool_map.get(guild_id)
    if pool_code is None:
        return None
    return pools.get(pool_code)

def get_reservations_and_totals(interaction: discord.Interaction):
    pool = get_pool_for_guild(interaction.guild_id)
    if pool is None:
        return None, None, None, None
    return (
        pool["washers"], pool["dryers"],
        pool.get("total_washers", 5),
        pool.get("total_dryers", 5),
    )

def schedule_reminder(pool_code, machine_type, number, user, channel, start_time):
    key = (pool_code, machine_type, number)
    if key in reminder_tasks:
        reminder_tasks[key].cancel()

    task = asyncio.create_task(reminder_task(pool_code, machine_type, number, user, channel, start_time))
    reminder_tasks[key] = task

async def reminder_task(pool_code, machine_type, number, user, channel, start_time):
    # Timings in seconds
    total_time = 45 * 60 if machine_type == "washer" else 60 * 60
    repeat_interval = 10 * 60

    elapsed = time.time() - start_time
    remaining = total_time - elapsed
    if remaining > 0:
        await asyncio.sleep(remaining)

    # Check if still reserved
    pool = pools.get(pool_code)
    if not pool:
        return

    machines = pool["washers"] if machine_type == "washer" else pool["dryers"]
    info = machines.get(number)
    if not info or info["user_id"] != user.id:
        return  # no longer reserved or by different user

    # First notification
    try:
        await channel.send(f"⏰ {user.mention} Your {machine_type} #{number} should be done!")
    except Exception:
        pass

    # Repeat reminders every 10 minutes
    while True:
        await asyncio.sleep(repeat_interval)
        pool = pools.get(pool_code)
        if not pool:
            return
        machines = pool["washers"] if machine_type == "washer" else pool["dryers"]
        info = machines.get(number)
        if not info or info["user_id"] != user.id:
            return
        try:
            await channel.send(f"🔔 Reminder: {user.mention}, your {machine_type} #{number} is still waiting for you!")
        except Exception:
            pass

@bot.tree.command(name="link", description="Link this server to a shared washer/dryer pool (admin only).")
@discord.app_commands.checks.has_permissions(administrator=True)
async def link(interaction: discord.Interaction, pool_code: str):
    guild_id = interaction.guild_id
    if guild_id is None:
        await interaction.response.send_message("❌ This command can only be used in a server.", ephemeral=True)
        return

    if pool_code not in pools:
        pools[pool_code] = {
            "washers": {},
            "dryers": {},
            "servers": set(),
            "total_washers": 5,
            "total_dryers": 5,
        }

    old_pool_code = server_pool_map.get(guild_id)
    if old_pool_code:
        pools[old_pool_code]["servers"].discard(guild_id)

    server_pool_map[guild_id] = pool_code
    pools[pool_code]["servers"].add(guild_id)

    save_data(pools)

    await interaction.response.send_message(f"✅ This server is now linked to pool `{pool_code}`.", ephemeral=True)

wash_group = discord.app_commands.Group(name="wash", description="Washer commands")

@wash_group.command(name="start", description="Reserve a washer and get reminders.")
async def wash_start(interaction: discord.Interaction, washer: int):
    user = interaction.user
    washers, dryers, total_washers, total_dryers = get_reservations_and_totals(interaction)
    if washers is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    if washer < 1 or washer > total_washers:
        await interaction.response.send_message(f"❌ Invalid washer number! There are only {total_washers} washers.", ephemeral=True)
        return

    if washer in washers:
        await interaction.response.send_message(f"❌ Washer #{washer} is already in use.", ephemeral=True)
        return

    washers[washer] = {"user_id": user.id, "start_time": time.time()}
    save_data(pools)

    await interaction.response.send_message(f"✅ Washer #{washer} reserved for you! I’ll ping you in 45 minutes.", ephemeral=False)

    pool = get_pool_for_guild(interaction.guild_id)
    channel = interaction.channel
    schedule_reminder(server_pool_map[interaction.guild_id], "washer", washer, user, channel, washers[washer]["start_time"])

@wash_group.command(name="status", description="Show status of all washers.")
async def wash_status(interaction: discord.Interaction):
    washers, dryers, total_washers, total_dryers = get_reservations_and_totals(interaction)
    if washers is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    status_lines = []
    for num in range(1, total_washers + 1):
        if num in washers:
            status_lines.append(f"🔴 Washer #{num}: In use")
        else:
            status_lines.append(f"🟢 Washer #{num}: Available")

    await interaction.response.send_message("\n".join(status_lines), ephemeral=False)

@wash_group.command(name="set", description="Set total number of washers for the pool (admin only).")
@discord.app_commands.checks.has_permissions(administrator=True)
async def wash_set(interaction: discord.Interaction, number: int):
    if number < 1:
        await interaction.response.send_message("❌ Number must be at least 1.", ephemeral=True)
        return

    pool = get_pool_for_guild(interaction.guild_id)
    if pool is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    pool["total_washers"] = number
    to_remove = [w for w in pool["washers"] if w > number]
    for w in to_remove:
        del pool["washers"][w]
    save_data(pools)

    await interaction.response.send_message(f"✅ Total washers set to {number} for this pool.")

bot.tree.add_command(wash_group)

dry_group = discord.app_commands.Group(name="dry", description="Dryer commands")

@dry_group.command(name="start", description="Reserve a dryer and get reminders.")
async def dry_start(interaction: discord.Interaction, dryer: int):
    user = interaction.user
    washers, dryers, total_washers, total_dryers = get_reservations_and_totals(interaction)
    if dryers is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    if dryer < 1 or dryer > total_dryers:
        await interaction.response.send_message(f"❌ Invalid dryer number! There are only {total_dryers} dryers.", ephemeral=True)
        return

    if dryer in dryers:
        await interaction.response.send_message(f"❌ Dryer #{dryer} is already in use.", ephemeral=True)
        return

    dryers[dryer] = {"user_id": user.id, "start_time": time.time()}
    save_data(pools)

    await interaction.response.send_message(f"✅ Dryer #{dryer} reserved for you! I’ll ping you in 60 minutes.", ephemeral=False)

    pool = get_pool_for_guild(interaction.guild_id)
    channel = interaction.channel
    schedule_reminder(server_pool_map[interaction.guild_id], "dryer", dryer, user, channel, dryers[dryer]["start_time"])

@dry_group.command(name="status", description="Show status of all dryers.")
async def dry_status(interaction: discord.Interaction):
    washers, dryers, total_washers, total_dryers = get_reservations_and_totals(interaction)
    if dryers is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    status_lines = []
    for num in range(1, total_dryers + 1):
        if num in dryers:
            status_lines.append(f"🔴 Dryer #{num}: In use")
        else:
            status_lines.append(f"🟢 Dryer #{num}: Available")

    await interaction.response.send_message("\n".join(status_lines), ephemeral=False)

@dry_group.command(name="set", description="Set total number of dryers for the pool (admin only).")
@discord.app_commands.checks.has_permissions(administrator=True)
async def dry_set(interaction: discord.Interaction, number: int):
    if number < 1:
        await interaction.response.send_message("❌ Number must be at least 1.", ephemeral=True)
        return

    pool = get_pool_for_guild(interaction.guild_id)
    if pool is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    pool["total_dryers"] = number
    to_remove = [d for d in pool["dryers"] if d > number]
    for d in to_remove:
        del pool["dryers"][d]
    save_data(pools)

    await interaction.response.send_message(f"✅ Total dryers set to {number} for this pool.")

bot.tree.add_command(dry_group)

@bot.tree.command(name="done", description="Mark a machine as done and free it.")
async def done(interaction: discord.Interaction, machine: str, number: int):
    user = interaction.user
    machine = machine.lower()

    washers, dryers, total_washers, total_dryers = get_reservations_and_totals(interaction)
    if washers is None or dryers is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    if machine == "washer":
        reservations = washers
        max_num = total_washers
    elif machine == "dryer":
        reservations = dryers
        max_num = total_dryers
    else:
        await interaction.response.send_message("❌ Machine must be 'washer' or 'dryer'.", ephemeral=True)
        return

    if number < 1 or number > max_num:
        await interaction.response.send_message(f"❌ Invalid {machine} number.", ephemeral=True)
        return

    if number not in reservations:
        await interaction.response.send_message(f"❌ That {machine} #{number} is not reserved.", ephemeral=True)
        return

    if reservations[number]["user_id"] != user.id:
        await interaction.response.send_message(f"❌ You do not own that reservation.", ephemeral=True)
        return

    del reservations[number]
    save_data(pools)

    # Cancel reminder task if exists
    pool_code = server_pool_map.get(interaction.guild_id)
    if pool_code:
        key = (pool_code, machine, number)
        task = reminder_tasks.get(key)
        if task:
            task.cancel()
            del reminder_tasks[key]

    await interaction.response.send_message(f"✅ {machine.capitalize()} #{number} is now free!")

@bot.tree.command(name="move", description="Move laundry from a washer to a dryer.")
async def move(interaction: discord.Interaction, washer: int, dryer: int):
    user = interaction.user
    washers, dryers, total_washers, total_dryers = get_reservations_and_totals(interaction)
    if washers is None or dryers is None:
        await interaction.response.send_message("❌ This server is not linked to any pool. Use /link first.", ephemeral=True)
        return

    if washer not in washers:
        await interaction.response.send_message(f"❌ Washer #{washer} is not reserved.", ephemeral=True)
        return

    if washers[washer]["user_id"] != user.id:
        await interaction.response.send_message(f"❌ You do not own washer #{washer}.", ephemeral=True)
        return

    if dryer < 1 or dryer > total_dryers:
        await interaction.response.send_message(f"❌ Invalid dryer number.", ephemeral=True)
        return

    if dryer in dryers:
        await interaction.response.send_message(f"❌ Dryer #{dryer} is already in use.", ephemeral=True)
        return

    # Move reservation from washer to dryer
    start_time = time.time()
    del washers[washer]
    dryers[dryer] = {"user_id": user.id, "start_time": start_time}
    save_data(pools)

    # Cancel washer reminder task
    pool_code = server_pool_map.get(interaction.guild_id)
    if pool_code:
        washer_key = (pool_code, "washer", washer)
        task = reminder_tasks.get(washer_key)
        if task:
            task.cancel()
            del reminder_tasks[washer_key]

        # Schedule dryer reminder task
        channel = interaction.channel
        schedule_reminder(pool_code, "dryer", dryer, user, channel, start_time)

    await interaction.response.send_message(f"✅ Moved laundry from washer #{washer} to dryer #{dryer}. I’ll ping you in 60 minutes.")

# ERROR HANDLERS FOR PERMISSION DENIED
@link.error
@wash_set.error
@dry_set.error
async def admin_error_handler(interaction: discord.Interaction, error):
    if isinstance(error, discord.app_commands.errors.MissingPermissions):
        await interaction.response.send_message("❌ You need admin permissions to use this command.", ephemeral=True)
    else:
        await interaction.response.send_message(f"❌ Error: {error}", ephemeral=True)
        
TOKEN = os.getenv("BOT_TOKEN")
bot.run(TOKEN)