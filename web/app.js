"use strict";

// Ascending is the natural first direction for text columns and the rank;
// every other column starts with the largest value.
const ASCENDING_FIRST = new Set(["rank", "login", "location", "company"]);
const NUMBER = new Intl.NumberFormat("en");
// The table holds this many rows: the first ones of the current order and
// filter. A row for each of a country's tens of thousands of users takes the
// browser many seconds to build and lay out.
const SHOWN = 100;

const state = { users: [], key: "rank", ascending: true, filter: "" };

function cell(row, text, className, title) {
    const td = document.createElement("td");
    td.textContent = text;
    if (className) {
        td.className = className;
    }
    if (title) {
        td.title = title;
    }
    row.append(td);
}

// A user GitHub would not count on some days has at least these counts.
function count(row, user, value) {
    if (user.missing_days) {
        const days = user.missing_days === 1 ? "1 day" : `${user.missing_days} days`;
        cell(row, `≥ ${NUMBER.format(value)}`, "num", `GitHub would not count ${days} of this user's activity`);
    } else {
        cell(row, NUMBER.format(value), "num");
    }
}

function sub(parent, text, className) {
    const span = document.createElement("span");
    span.className = className;
    span.textContent = text;
    parent.append(span);
}

function userCell(row, user) {
    const td = document.createElement("td");
    const box = document.createElement("div");
    box.className = "user";
    const img = document.createElement("img");
    img.src = `${user.avatar}${user.avatar.includes("?") ? "&" : "?"}s=64`;
    img.alt = "";
    img.loading = "lazy";
    const text = document.createElement("div");
    const link = document.createElement("a");
    link.href = `https://github.com/${user.login}`;
    link.textContent = user.login;
    text.append(link);
    if (user.name) {
        sub(text, user.name, "sub");
    }
    // Shown only where the Location and Company columns do not fit.
    for (const value of [user.location, user.company]) {
        if (value) {
            sub(text, value, "sub folded");
        }
    }
    box.append(img, text);
    td.append(box);
    row.append(td);
}

function compare(a, b) {
    const x = a[state.key];
    const y = b[state.key];
    let order = 0;
    if (typeof x === "number") {
        order = x - y;
    } else {
        // Users with nothing in a text column sort last either way.
        if (!x || !y) {
            return (x ? 0 : 1) - (y ? 0 : 1);
        }
        order = x.localeCompare(y, undefined, { sensitivity: "base" });
    }
    return state.ascending ? order : -order;
}

function render() {
    const needle = state.filter.toLowerCase();
    const shown = needle
        ? state.users.filter((user) => user.haystack.includes(needle))
        : state.users.slice();
    shown.sort(compare);
    const matching = needle ? `${NUMBER.format(shown.length)} matching users` : `${NUMBER.format(shown.length)} users`;
    document.getElementById("shown").textContent =
        shown.length > SHOWN ? `Showing the first ${SHOWN} of ${matching}; filter or sort to see others.` : `Showing ${matching}.`;
    const body = document.createDocumentFragment();
    for (const user of shown.slice(0, SHOWN)) {
        const row = document.createElement("tr");
        cell(row, NUMBER.format(user.rank), "num");
        userCell(row, user);
        cell(row, user.location ?? "");
        cell(row, user.company ?? "");
        cell(row, NUMBER.format(user.followers), "num");
        count(row, user, user.public);
        count(row, user, user.private);
        body.append(row);
    }
    document.getElementById("rows").replaceChildren(body);
    for (const button of document.querySelectorAll("th button")) {
        if (button.dataset.key === state.key) {
            button.setAttribute("aria-sort", state.ascending ? "ascending" : "descending");
        } else {
            button.removeAttribute("aria-sort");
        }
    }
}

function day(iso) {
    return iso.slice(0, 10);
}

async function load(key) {
    const response = await fetch(`data/${key}.json`);
    if (!response.ok) {
        throw new Error(`data/${key}.json: HTTP ${response.status}`);
    }
    const data = await response.json();
    state.users = data.users.map((user, index) => ({
        ...user,
        rank: index + 1,
        haystack: [user.login, user.name, user.location, user.company].filter(Boolean).join(" ").toLowerCase(),
    }));
    document.title = `GitHub users in ${data.name} by public contributions`;
    document.getElementById("terms").textContent = data.terms.map((term) => `“${term}”`).join(", ");
    const period = data.period ? `, contributions from ${day(data.period.from)} to ${day(data.period.to)}` : "";
    const partial = data.limit === null ? "" : ` (a trial run, stopped at ${data.limit} users)`;
    document.getElementById("summary").textContent =
        `${NUMBER.format(data.users.length)} users${period}, collected ${day(data.generated)}${partial}.`;
    render();
}

async function main() {
    const response = await fetch("data/index.json");
    if (!response.ok) {
        throw new Error(`data/index.json: HTTP ${response.status}`);
    }
    const countries = await response.json();
    const select = document.getElementById("country");
    for (const country of countries) {
        select.append(new Option(country.name, country.key));
    }
    const wanted = location.hash.slice(1);
    if (countries.some((country) => country.key === wanted)) {
        select.value = wanted;
    }
    select.addEventListener("change", () => {
        location.hash = select.value;
        load(select.value).catch(fail);
    });
    for (const button of document.querySelectorAll("th button")) {
        button.addEventListener("click", () => {
            const key = button.dataset.key;
            state.ascending = key === state.key ? !state.ascending : ASCENDING_FIRST.has(key);
            state.key = key;
            render();
        });
    }
    document.getElementById("filter").addEventListener("input", (event) => {
        state.filter = event.target.value;
        render();
    });
    await load(select.value);
}

function fail(error) {
    document.getElementById("summary").textContent = `Could not load the data: ${error.message}`;
}

main().catch(fail);
