import type { ReactNode } from "react";
import List from "@mui/material/List";
import ListItem from "@mui/material/ListItem";
import ListItemButton from "@mui/material/ListItemButton";
import ListItemIcon from "@mui/material/ListItemIcon";
import ListItemText from "@mui/material/ListItemText";
import Stack from "@mui/material/Stack";
import HomeRoundedIcon from "@mui/icons-material/HomeRounded";
import AnalyticsRoundedIcon from "@mui/icons-material/AnalyticsRounded";
import TimelineIcon from "@mui/icons-material/Timeline";
import AltRouteRoundedIcon from "@mui/icons-material/AltRouteRounded";
import HelpRoundedIcon from "@mui/icons-material/HelpRounded";

export type DashboardPage = "home" | "runs" | "analytics" | "logs";

export default function MenuContent({
  selectedPage,
  onSelectPage,
}: {
  selectedPage: DashboardPage;
  onSelectPage: (page: DashboardPage) => void;
}) {
  const mainListItems = [
    { text: "Home", icon: <HomeRoundedIcon />, key: "home" },
    { text: "Runs", icon: <AltRouteRoundedIcon />, key: "runs" },
    { text: "Analytics", icon: <AnalyticsRoundedIcon />, key: "analytics" },
    { text: "Session Logs", icon: <TimelineIcon />, key: "logs" },
  ] satisfies Array<{
    text: string;
    icon: ReactNode;
    key: DashboardPage;
  }>;

  return (
    <Stack sx={{ flexGrow: 1, p: 1, justifyContent: "space-between" }}>
      <List dense>
        {mainListItems.map((item) => (
          <ListItem key={item.key} disablePadding sx={{ display: "block" }}>
            <ListItemButton
              onClick={() => onSelectPage(item.key)}
              selected={selectedPage === item.key}
            >
              <ListItemIcon>{item.icon}</ListItemIcon>
              <ListItemText primary={item.text} />
            </ListItemButton>
          </ListItem>
        ))}
      </List>

      <List dense>
        <ListItem disablePadding sx={{ display: "block" }}>
          <ListItemButton
            onClick={() => {
              window.open("mailto:support@otas.com", "_blank");
            }}
          >
            <ListItemIcon>
              <HelpRoundedIcon />
            </ListItemIcon>
            <ListItemText primary="Feedback" />
          </ListItemButton>
        </ListItem>
      </List>
    </Stack>
  );
}
