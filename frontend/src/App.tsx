import { Navigate, Route, Routes, useLocation } from "react-router-dom";
import useUser from "./api/user";
import { ApiError } from "./api/dataTypes";
import hasPermission, { type Operation } from "./api/operations";
import Preloader from "./components/Preloader";
import ScrollToTop from "./utils/scrollToTop";
import displayError from "./utils/displayError";
import MessageFromBackend from "./components/MessageFromBackend";
import HelpNotices from "./components/HelpNotices";
import { useRefreshSession, useSessionVersion } from "./api/session";
import HelpPage, { HelpArticlePage, WhatsNewPage } from "./pages/HelpPage";

import NotFoundPage from "./pages/NotFoundPage";
import NoPermissionPage from "./pages/NoPermissionPage";
import AuthPage from "./pages/AuthPage";
import IndexPage from "./pages/IndexPage";

import DebugPage from "./pages/DebugPage";
import BugReportsPage from "./pages/BugReportsPage";
import EventPage from "./pages/EventPage";
import EventsFullPage from "./pages/EventsFullPage";
import EventsPage from "./pages/EventsPage";
import FontsPage from "./pages/FontsPage";
import LogPage from "./pages/LogPage";
import ManagersPage from "./pages/ManagersPage";
import PrintTicketsPage from "./pages/PrintTicketsPage";
import ProfilePage from "./pages/ProfilePage";
import ScannerPage from "./pages/ScannerPage";
import ScannerEventsPage from "./pages/ScannerEventsPage";
import StaffPage from "./pages/StaffPage";
import TicketsPage from "./pages/TicketsPage";
import UsersPage from "./pages/UsersPage";


export default function App()
{
	const user = useUser();
	const temporaryFailure = user.isRefetchError && user.data.auth &&
		(user.error instanceof TypeError || user.error instanceof SyntaxError || (user.error instanceof ApiError && (user.error.status ?? 0) >= 500));
	const sessionVersion = useSessionVersion();
	const location = useLocation();
	useRefreshSession(location.pathname);
	const from = location.state?.from;
	const returnPath = typeof from == "string" && from.startsWith("/") && !from.startsWith("//") && from != "/auth" ? from : "/";

	function ProtectedRoute(permission: Operation | null, path: string, element: JSX.Element)
	{
		return <Route path={path} element={
			!user.data?.auth ? <Navigate to="/auth" replace state={{ from: location.pathname + location.search }} /> : (
				permission == null || hasPermission(user, permission) ? element : <NoPermissionPage />
			)
		} />;
	}

	return <div className="root">
		<div className="stage-banner" role="status">
			<strong>Тестовая среда</strong>
			<span>Изменения не затронут рабочую базу</span>
		</div>
		<ScrollToTop />
		<MessageFromBackend />

		{user.isLoading && <Preloader />}
		{temporaryFailure ? <div role="alert" className="session-warning danger-text">
			<span>Не удалось обновить данные пользователя.</span>
			<button type="button" className="button button_small" disabled={user.isFetching} onClick={() => void user.refetch()}>
				Проверить снова
			</button>
		</div> : displayError(user)}
		{(user.isSuccess || temporaryFailure) &&
			<Routes key={`routes:${sessionVersion}`}>
				<Route path="/auth" element={!user.data?.auth ? <AuthPage /> : <Navigate to={returnPath} replace />} />
				{ProtectedRoute("scan_tickets", "/scanner", <ScannerEventsPage />)}
				{ProtectedRoute("scan_tickets", "/scanner/:eventId", <ScannerPage />)}
				{ProtectedRoute("scan_tickets", "/scanner/:eventId/merch", <ScannerPage operation="merch" />)}
				{ProtectedRoute(null, "/", <IndexPage />)}
				{ProtectedRoute(null, "/profile", <ProfilePage />)}
				{ProtectedRoute(null, "/help", <HelpPage />)}
				{ProtectedRoute(null, "/help/:articleId", <HelpArticlePage />)}
				{ProtectedRoute(null, "/whats-new", <WhatsNewPage />)}
				{ProtectedRoute(null, "/whats-new/:releaseId", <WhatsNewPage />)}
				{ProtectedRoute("page_events", "/events", <EventsPage />)}
				{ProtectedRoute("page_events", "/events/:eventId", <EventPage />)}
				{ProtectedRoute("page_events", "/events/:eventId/tickets", <TicketsPage />)}
				{ProtectedRoute("page_events", "/events/:eventId/print_tickets", <PrintTicketsPage />)}
				{ProtectedRoute("page_staff", "/staff", <StaffPage />)}
				{ProtectedRoute("page_debug", "/d", <DebugPage />)}
				{ProtectedRoute("page_debug", "/d/log", <LogPage />)}
				{ProtectedRoute("page_debug", "/d/bug-reports", <BugReportsPage />)}
				{ProtectedRoute("page_debug_users", "/d/users", <UsersPage />)}
				{ProtectedRoute("page_debug_events", "/d/events", <EventsFullPage />)}
				{ProtectedRoute("page_fonts", "/fonts", <FontsPage />)}
				{ProtectedRoute("page_managers", "/managers", <ManagersPage />)}
				{ProtectedRoute(null, "*", <NotFoundPage />)}
			</Routes>
		}
		{user.data?.auth && <HelpNotices key={`notices:${sessionVersion}`} />}
	</div>;
}
